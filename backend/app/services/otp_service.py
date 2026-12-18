"""Redis-backed OTP verification, rate limiting, cross-call lockout, and auth sessions."""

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
    """Manages active WebSocket subscribers listening for development mock SMS OTPs."""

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


def mask_phone(phone: str) -> str:
    """Redact all but the last 4 digits of a phone number for safe logging."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) <= 4:
        return "****"
    return f"******{digits[-4:]}"


def _otp_key(customer_id: str) -> str:
    return f"otp:{customer_id}"


def _otp_gen_limit_key(customer_id: str) -> str:
    return f"otp_gen:{customer_id}"


def _otp_hourly_fail_key(customer_id: str) -> str:
    return f"otp_fail_1h:{customer_id}"


def _otp_hourly_lock_key(customer_id: str) -> str:
    return f"otp_lock_1h:{customer_id}"


def _auth_session_key(session_id: str) -> str:
    return f"auth_session:{session_id}"


async def is_account_otp_locked(customer_id: str) -> bool:
    """Return True if the customer crossed the 1-hour cross-call OTP failure threshold."""
    client = get_redis_client()
    return bool(await client.exists(_otp_hourly_lock_key(customer_id)))


async def create_and_send_otp(
    *,
    customer_id: str,
    phone: str,
    customer_name: str,
) -> dict[str, Any]:
    """Generate a 6-digit OTP with 3/15m generation rate limit and optional dev logging."""
    settings = get_settings()
    client = get_redis_client()

    if await is_account_otp_locked(customer_id):
        ttl = max(0, await client.ttl(_otp_hourly_lock_key(customer_id)))
        logger.warning(f"[OTP] Blocked OTP generation for locked customer_id={customer_id}")
        return {
            "status": "locked_out",
            "customer_id": customer_id,
            "retry_after_seconds": ttl,
        }

    gen_key = _otp_gen_limit_key(customer_id)
    gen_count = await client.incr(gen_key)
    if gen_count == 1:
        await client.expire(gen_key, settings.otp_rate_limit_window_seconds)
    if gen_count > settings.otp_rate_limit_max_requests:
        retry_after = max(0, await client.ttl(gen_key))
        logger.warning(
            f"[OTP] Rate limited OTP generation for customer_id={customer_id} "
            f"count={gen_count}/{settings.otp_rate_limit_max_requests}"
        )
        return {
            "status": "rate_limited",
            "customer_id": customer_id,
            "retry_after_seconds": retry_after,
        }

    ttl = settings.otp_ttl_seconds
    code = f"{secrets.randbelow(1_000_000):06d}"

    otp_payload = {
        "code": code,
        "attempts": 0,
        "phone_last4": phone[-4:] if phone else "",
    }
    await client.set(_otp_key(customer_id), json.dumps(otp_payload), ex=ttl)

    logger.info(
        f"[OTP] Issued OTP customer_id={customer_id} phone={mask_phone(phone)} ttl={ttl}s"
    )

    latest_payload = {
        "status": "sent",
        "customer_id": customer_id,
        "customer_name": customer_name,
        "phone": phone,
        "code": code,
        "ttl_seconds": ttl,
        "created_at": datetime.now(UTC).isoformat(),
    }

    if settings.enable_mock_sms:
        await client.set(LATEST_OTP_REDIS_KEY, json.dumps(latest_payload), ex=ttl)
        logger.warning(
            f"\n{'=' * 62}\n"
            f"[MOCK SMS] OTP for {customer_name} ({mask_phone(phone)}): {code}\n"
            f"{'=' * 62}"
        )
        await mock_sms_broadcaster.broadcast({"event": "mock_sms_otp", **latest_payload})
        return latest_payload

    return {
        "status": "sent",
        "customer_id": customer_id,
        "ttl_seconds": ttl,
        "created_at": latest_payload["created_at"],
    }


async def get_latest_otp() -> dict[str, Any] | None:
    """Return latest mock OTP only when debug/mock SMS mode is enabled."""
    settings = get_settings()
    if not (settings.enable_debug_endpoints and settings.enable_mock_sms):
        return None
    client = get_redis_client()
    raw = await client.get(LATEST_OTP_REDIS_KEY)
    if not raw:
        return None
    data = json.loads(raw)
    remaining_ttl = await client.ttl(LATEST_OTP_REDIS_KEY)
    data["remaining_ttl_seconds"] = max(remaining_ttl, 0)
    return data


async def verify_otp(customer_id: str, spoken_code: str) -> dict[str, Any]:
    """Verify a 6-digit OTP enforcing both 2/call and 5/hour account lockouts."""
    settings = get_settings()
    cleaned_code = re.sub(r"\D", "", spoken_code or "")
    client = get_redis_client()

    if await is_account_otp_locked(customer_id):
        return {"status": "locked_out", "lock_scope": "account_hourly"}

    key = _otp_key(customer_id)
    raw = await client.get(key)
    if not raw:
        return {"status": "expired"}

    payload = json.loads(raw)

    if cleaned_code and secrets.compare_digest(cleaned_code, payload["code"]):
        await client.delete(key, _otp_hourly_fail_key(customer_id))
        logger.info(f"[OTP] Verified customer_id={customer_id}")
        return {"status": "verified"}

    # Track both per-call attempt count (max 2) and 1-hour cross-call failure count (max 5).
    hourly_key = _otp_hourly_fail_key(customer_id)
    hourly_failures = await client.incr(hourly_key)
    if hourly_failures == 1:
        await client.expire(hourly_key, settings.otp_lockout_window_seconds)

    attempts = int(payload.get("attempts", 0)) + 1

    if hourly_failures >= settings.otp_max_failures_per_hour:
        await client.set(
            _otp_hourly_lock_key(customer_id),
            "1",
            ex=settings.otp_lockout_window_seconds,
        )
        await client.delete(key)
        logger.warning(
            f"[OTP] Account locked for 1h customer_id={customer_id} "
            f"hourly_failures={hourly_failures}"
        )
        return {"status": "locked_out", "lock_scope": "account_hourly"}

    max_call_attempts = settings.otp_max_attempts_per_call
    if attempts >= max_call_attempts:
        await client.delete(key)
        logger.warning(f"[OTP] Call locked out after {attempts} attempts customer_id={customer_id}")
        return {"status": "locked_out", "lock_scope": "call"}

    payload["attempts"] = attempts
    remaining_ttl = await client.ttl(key)
    ttl_to_keep = remaining_ttl if remaining_ttl and remaining_ttl > 0 else settings.otp_ttl_seconds
    await client.set(key, json.dumps(payload), ex=ttl_to_keep)

    return {
        "status": "retry",
        "attempts_left": max_call_attempts - attempts,
    }


async def create_auth_session(
    *,
    session_id: str,
    customer_id: str,
    ttl_seconds: int | None = None,
) -> dict[str, Any]:
    """Persist an authenticated voice session in Redis (default TTL 1800s)."""
    settings = get_settings()
    ttl = ttl_seconds or settings.auth_session_ttl_seconds
    payload = {
        "session_id": session_id,
        "customer_id": str(customer_id),
        "verified": True,
        "created_at": datetime.now(UTC).isoformat(),
    }
    client = get_redis_client()
    await client.set(_auth_session_key(session_id), json.dumps(payload), ex=ttl)
    return payload


async def validate_auth_session(
    *,
    session_id: str,
    customer_id: str,
) -> bool:
    """Return True only when session_id exists in Redis and matches verified customer_id."""
    if not session_id or not customer_id:
        return False
    client = get_redis_client()
    raw = await client.get(_auth_session_key(session_id))
    if not raw:
        return False
    data = json.loads(raw)
    return bool(
        data.get("verified") is True
        and str(data.get("customer_id")) == str(customer_id)
    )


async def revoke_auth_session(session_id: str) -> None:
    """Remove an authenticated session from Redis."""
    if not session_id:
        return
    client = get_redis_client()
    await client.delete(_auth_session_key(session_id))
