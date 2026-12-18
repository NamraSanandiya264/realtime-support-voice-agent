"""Non-blocking WebSocket event bus and active call snapshot store for Agent Desk UI."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from fastapi import WebSocket
from loguru import logger


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat()


class AgentDeskEventBus:
    """Broadcasts live call/ticket events over /ws/agent-desk and tracks active call snapshot."""

    def __init__(self) -> None:
        self._connections: set[WebSocket] = set()
        self._lock = asyncio.Lock()
        self._active_call: dict[str, Any] | None = None

    async def connect(self, websocket: WebSocket) -> None:
        """Accept and register a /ws/agent-desk client."""
        await websocket.accept()
        async with self._lock:
            self._connections.add(websocket)

    async def disconnect(self, websocket: WebSocket) -> None:
        """Remove a closed or disconnected /ws/agent-desk client."""
        async with self._lock:
            self._connections.discard(websocket)

    def get_active_snapshot(self) -> dict[str, Any]:
        """Return a safe copy of the current active call snapshot or idle marker."""
        if self._active_call is None:
            return {"active": False}
        return deepcopy(self._active_call)

    async def emit(
        self,
        event_type: str,
        *,
        session_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Send an envelope event to all connected desk clients without raising."""
        envelope = {
            "type": event_type,
            "session_id": session_id,
            "timestamp": _utc_iso(),
            "payload": payload or {},
        }
        async with self._lock:
            targets = list(self._connections)

        stale: list[WebSocket] = []
        for ws in targets:
            try:
                await ws.send_json(envelope)
            except Exception:
                stale.append(ws)

        if stale:
            async with self._lock:
                for ws in stale:
                    self._connections.discard(ws)

    async def start_call(self, *, session_id: str, mock_sms_enabled: bool) -> None:
        """Initialize active call snapshot and broadcast call_started."""
        started_at = _utc_iso()
        self._active_call = {
            "active": True,
            "session_id": session_id,
            "started_at": started_at,
            "mock_sms_enabled": mock_sms_enabled,
            "node": "greet_and_identify",
            "otp_status": "not_started",
            "customer_name": None,
            "awaiting_confirmation": False,
            "transcript": [],
            "tool_events": [],
        }
        await self.emit(
            "call_started",
            session_id=session_id,
            payload={
                "session_id": session_id,
                "started_at": started_at,
                "mock_sms_enabled": mock_sms_enabled,
            },
        )

    async def update_node(
        self,
        *,
        session_id: str,
        node: str,
        otp_status: str,
        customer_name: str | None = None,
        awaiting_confirmation: bool = False,
    ) -> None:
        """Update active call node/OTP snapshot (redacting name until verified) and emit."""
        safe_name = customer_name if otp_status == "verified" else None
        if self._active_call and self._active_call.get("session_id") == session_id:
            self._active_call["node"] = node
            self._active_call["otp_status"] = otp_status
            self._active_call["customer_name"] = safe_name
            self._active_call["awaiting_confirmation"] = awaiting_confirmation

        payload: dict[str, Any] = {
            "node": node,
            "otp_status": otp_status,
            "awaiting_confirmation": awaiting_confirmation,
        }
        if safe_name:
            payload["customer_name"] = safe_name

        await self.emit("node_changed", session_id=session_id, payload=payload)

    async def append_transcript(
        self,
        *,
        session_id: str,
        role: str,
        text: str,
        node: str,
    ) -> None:
        """Append a live transcript turn and emit transcript_turn."""
        cleaned = (text or "").strip()
        if not cleaned:
            return
        entry = {
            "role": role,
            "text": cleaned,
            "node": node,
            "timestamp": _utc_iso(),
        }
        if self._active_call and self._active_call.get("session_id") == session_id:
            transcript = self._active_call.setdefault("transcript", [])
            transcript.append(entry)
            if len(transcript) > 100:
                del transcript[:-100]

        await self.emit(
            "transcript_turn",
            session_id=session_id,
            payload={"role": role, "text": cleaned, "node": node},
        )

    async def append_tool_event(
        self,
        *,
        session_id: str,
        tool_name: str,
        status: str,
        label: str,
    ) -> None:
        """Record a non-blocking tool_event chip (never holding OTP codes or raw PII)."""
        entry = {
            "tool_name": tool_name,
            "status": status,
            "label": label,
            "timestamp": _utc_iso(),
        }
        if self._active_call and self._active_call.get("session_id") == session_id:
            events = self._active_call.setdefault("tool_events", [])
            events.append(entry)
            if len(events) > 50:
                del events[:-50]

        await self.emit(
            "tool_event",
            session_id=session_id,
            payload={"tool_name": tool_name, "status": status, "label": label},
        )

    async def end_call(self, *, session_id: str, outcome: str) -> None:
        """Clear active call snapshot on completion/disconnect and emit call_ended."""
        if self._active_call and self._active_call.get("session_id") == session_id:
            self._active_call = None
        try:
            await self.emit(
                "call_ended",
                session_id=session_id,
                payload={"session_id": session_id, "outcome": outcome},
            )
        except Exception as exc:
            logger.debug(f"Agent desk end_call emit skipped: {exc}")


agent_desk_bus = AgentDeskEventBus()
