"""Redis-backed 6-digit OTP service with 5-minute TTL, 2-attempt limit, and WebSocket broadcast."""

import asyncio
import json
import re
import secrets
from datetime import UTC, datetime
from typing import Any

import redis.asyncio as aioredis
from fastapi import WebSocket
from loguru import logger

from app.config import get_settings

MAX_OTP_ATTEMPTS = 2
LATEST_OTP_REDIS_KEY = "latest_otp"


class MockSMSBroadcaster:
    """Manages active WebSocket subscribers listening for live mock SMS OTPs."""

    def __init__(self) -> None:
        self._connections: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._connections.add(websocket)

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            self._connections.discard(websocket)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        async with self._lock:
            clients = list(self._connections)

        stale: list[WebSocket] = []
        for ws in clients:
            try:
                await ws.send_json(payload)
            except Exception:
                stale.append(ws)

        if stale:
            async with self._lock:
                for ws in stale:
                    self._connections.discard(ws)


mock_sms_broadcaster = MockSMSBroadcaster()
_redis_client: aioredis.Redis | None = None


def get_redis_client() -> aioredis.Redis:
    """Return a shared async Redis client."""
    global _redis_client
    if _redis_client is None:
        settings = get_settings()
        _redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)
    return _redis_client


async def close_redis() -> None:
    """Close the shared Redis client on application shutdown."""
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None


def _otp_key(customer_id: str) -> str:
    return f"otp:{customer_id}"


async def create_and_send_otp(
    *,
    customer_id: str,
    phone: str,
    customer_name: str,
) -> dict[str, Any]:
    """Generate a 6-digit OTP, store it in Redis with TTL, log it, and broadcast over WS."""
    settings = get_settings()
    ttl = settings.otp_ttl_seconds
    code = f"{secrets.randbelow(1_000_000):06d}"

    otp_payload = {
        "code": code,
        "attempts": 0,
        "phone": phone,
        "customer_name": customer_name,
    }

    latest_payload = {
        "customer_id": customer_id,
        "customer_name": customer_name,
        "phone": phone,
        "code": code,
        "ttl_seconds": ttl,
        "created_at": datetime.now(UTC).isoformat(),
    }

    client = get_redis_client()
    await client.set(_otp_key(customer_id), json.dumps(otp_payload), ex=ttl)
    await client.set(LATEST_OTP_REDIS_KEY, json.dumps(latest_payload), ex=ttl)

    logger.warning(
        f"\n{'=' * 62}\n"
        f"[MOCK SMS] OTP for {customer_name} ({phone}): {code}\n"
        f"{'=' * 62}"
    )

    await mock_sms_broadcaster.broadcast(
        {
            "event": "mock_sms_otp",
            **latest_payload,
        }
    )

    return latest_payload


async def get_latest_otp() -> dict[str, Any] | None:
    """Return the latest active OTP payload from Redis, or None if expired/absent."""
    client = get_redis_client()
    raw = await client.get(LATEST_OTP_REDIS_KEY)
    if not raw:
        return None
    data = json.loads(raw)
    remaining_ttl = await client.ttl(LATEST_OTP_REDIS_KEY)
    data["remaining_ttl_seconds"] = max(remaining_ttl, 0)
    return data


async def verify_otp(customer_id: str, spoken_code: str) -> dict[str, Any]:
    """Verify a spoken 6-digit OTP against Redis with a strict 2-attempt limit."""
    cleaned_code = re.sub(r"\D", "", spoken_code or "")
    client = get_redis_client()
    key = _otp_key(customer_id)

    raw = await client.get(key)
    if not raw:
        return {"status": "expired"}

    payload = json.loads(raw)

    if cleaned_code and cleaned_code == payload["code"]:
        await client.delete(key)
        return {"status": "verified"}

    attempts = int(payload.get("attempts", 0)) + 1
    if attempts >= MAX_OTP_ATTEMPTS:
        await client.delete(key)
        return {"status": "locked_out"}

    payload["attempts"] = attempts
    remaining_ttl = await client.ttl(key)
    ttl_to_keep = remaining_ttl if remaining_ttl and remaining_ttl > 0 else get_settings().otp_ttl_seconds
    await client.set(key, json.dumps(payload), ex=ttl_to_keep)

    return {
        "status": "retry",
        "attempts_left": MAX_OTP_ATTEMPTS - attempts,
    }
