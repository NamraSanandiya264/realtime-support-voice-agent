"""FastAPI server exposing SmallWebRTC signaling endpoints and the prebuilt test client."""

import asyncio
import socket
import sys
import uuid
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from loguru import logger
from pydantic import BaseModel
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.request_handler import (
    SmallWebRTCPatchRequest,
    SmallWebRTCRequest,
    SmallWebRTCRequestHandler,
)
from pipecat_ai_small_webrtc_prebuilt.frontend import SmallWebRTCPrebuiltUI

from app.config import get_settings
from app.db.session import async_session_factory, close_db, init_db
from app.pipeline.bot import run_bot
from app.rag.embeddings import warmup_embeddings
from app.services.event_bus import agent_desk_bus
from app.services.handoff_service import (
    list_handoff_tickets,
    serialize_handoff_ticket,
    update_handoff_ticket_status,
)
from app.services.otp_service import close_redis, get_latest_otp, mock_sms_broadcaster

_ORIGINAL_GETADDRINFO = socket.getaddrinfo
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", None})


def _prefer_ipv4_getaddrinfo(
    host: Any,
    port: Any,
    family: int = 0,
    type: int = 0,
    proto: int = 0,
    flags: int = 0,
):
    """Avoid IPv6 handshake hangs on networks with broken IPv6 routing."""
    results = _ORIGINAL_GETADDRINFO(host, port, family, type, proto, flags)
    if family == 0 and host not in _LOCAL_HOSTS:
        ipv4_results = [entry for entry in results if entry[0] == socket.AF_INET]
        if ipv4_results:
            return ipv4_results
    return results


socket.getaddrinfo = _prefer_ipv4_getaddrinfo

settings = get_settings()

logger.remove()
logger.add(sys.stderr, level=settings.log_level.upper())

small_webrtc_handler = SmallWebRTCRequestHandler()
active_sessions: dict[str, dict[str, Any]] = {}


async def _run_bot_session(connection: SmallWebRTCConnection, session_id: str) -> None:
    """Run the bot pipeline for a session and clean up session state afterward."""
    try:
        await run_bot(connection, settings)
    finally:
        active_sessions.pop(session_id, None)


def _require_configured_keys() -> None:
    """Raise HTTP 503 if required provider API keys are still missing."""
    missing = settings.missing_api_keys()
    if missing:
        raise HTTPException(
            status_code=503,
            detail=f"Missing required API keys in .env: {', '.join(missing)}",
        )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialize PostgreSQL schema on startup and clean up connections on shutdown."""
    try:
        await init_db()
        logger.info("PostgreSQL schema verified.")
    except Exception as exc:
        logger.error(
            "Failed to initialize PostgreSQL ({}). Ensure Docker Postgres is running.",
            exc,
        )
        raise

    missing = settings.missing_api_keys()
    if missing:
        logger.warning(
            "Missing or placeholder API keys detected ({}). "
            "Set them in backend/.env before placing a test call.",
            ", ".join(missing),
        )
    else:
        logger.info("All required provider API keys loaded.")

    loop_module = type(asyncio.get_running_loop()).__module__
    if "uvloop" in loop_module:
        logger.warning(
            "Running under uvloop ({}). uvloop bypasses socket.getaddrinfo IPv4 preference "
            "and may cause provider handshake timeouts; start uvicorn with `--loop asyncio`.",
            loop_module,
        )

    if settings.rag_enabled:
        await warmup_embeddings()
        logger.info("RAG embedding model warmed up.")

    yield

    logger.info("Shutting down SmallWebRTC handler, Redis, and PostgreSQL...")
    active_sessions.clear()
    await small_webrtc_handler.close()
    await close_redis()
    await close_db()


app = FastAPI(
    title="Voice Ops Agent",
    description="Phase 4 real-time WebRTC support voice agent with split-screen Agent Desk.",
    version="0.4.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class HandoffStatusUpdateRequest(BaseModel):
    status: str


# Mount Pipecat's prebuilt WebRTC browser test UI at /prebuilt
app.mount("/prebuilt", SmallWebRTCPrebuiltUI)


@app.get("/", include_in_schema=False)
async def root_redirect() -> RedirectResponse:
    """Redirect root directly to the prebuilt WebRTC test client."""
    return RedirectResponse(url="/prebuilt/")


@app.get("/health")
async def health() -> dict[str, object]:
    """Basic readiness and configuration check endpoint."""
    missing = settings.missing_api_keys()
    return {
        "status": "ok",
        "phase": 2,
        "keys_configured": len(missing) == 0,
        "missing_keys": missing,
    }


@app.get("/api/debug/latest-otp")
async def debug_latest_otp() -> dict[str, Any]:
    """Return the most recently generated mock SMS OTP when explicitly enabled for dev."""
    if not settings.enable_debug_endpoints:
        raise HTTPException(status_code=404, detail="Debug endpoints are disabled.")
    latest = await get_latest_otp()
    if latest is None:
        return {
            "active": False,
            "otp": None,
            "message": "No active OTP generated yet.",
        }
    return {
        "active": True,
        **latest,
    }


@app.get("/api/config/public")
async def public_config() -> dict[str, Any]:
    """Return non-sensitive runtime flags for the split-screen frontend."""
    return {
        "mock_sms_enabled": bool(settings.enable_debug_endpoints and settings.enable_mock_sms),
        "otp_ttl_seconds": settings.otp_ttl_seconds,
    }


@app.get("/api/calls/active")
async def active_call_snapshot() -> dict[str, Any]:
    """Return live snapshot of the currently active call for page refresh re-hydration."""
    return agent_desk_bus.get_active_snapshot()


@app.get("/api/handoffs")
async def get_handoffs() -> dict[str, Any]:
    """Return the 25 most recent HandoffTicket records with strict privacy redaction."""
    async with async_session_factory() as db:
        tickets = await list_handoff_tickets(db, limit=25)
    return {"tickets": [serialize_handoff_ticket(t) for t in tickets]}


@app.patch("/api/handoffs/{ticket_id}")
async def patch_handoff_status(
    ticket_id: str,
    body: HandoffStatusUpdateRequest,
) -> dict[str, Any]:
    """Transition handoff ticket status (OPEN -> ASSIGNED -> RESOLVED) with AuditLog."""
    try:
        ticket_uuid = uuid.UUID(ticket_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid ticket UUID.") from exc

    async with async_session_factory() as db:
        try:
            updated = await update_handoff_ticket_status(db, ticket_uuid, body.status)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="Handoff ticket not found.")
        await db.commit()
        await db.refresh(updated)
        serialized = serialize_handoff_ticket(updated)

    await agent_desk_bus.emit(
        "handoff_updated",
        session_id=updated.session_id,
        payload=serialized,
    )
    return serialized


@app.websocket("/ws/agent-desk")
async def ws_agent_desk(websocket: WebSocket) -> None:
    """Real-time WebSocket stream for Customer Phone & Human Agent Desk panels."""
    await agent_desk_bus.connect(websocket)
    try:
        snapshot = agent_desk_bus.get_active_snapshot()
        if snapshot.get("active"):
            await websocket.send_json(
                {
                    "type": "call_snapshot",
                    "session_id": snapshot.get("session_id"),
                    "timestamp": snapshot.get("started_at"),
                    "payload": snapshot,
                }
            )
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        await agent_desk_bus.disconnect(websocket)
    except Exception:
        await agent_desk_bus.disconnect(websocket)


@app.websocket("/ws/mock-sms")
async def ws_mock_sms(websocket: WebSocket) -> None:
    """Stream mock SMS OTPs only when both debug endpoints and mock SMS are enabled."""
    if not (settings.enable_debug_endpoints and settings.enable_mock_sms):
        await websocket.close(code=1008, reason="Mock SMS WebSocket is disabled.")
        return
    await mock_sms_broadcaster.connect(websocket)
    try:
        latest = await get_latest_otp()
        if latest is not None:
            await websocket.send_json({"event": "mock_sms_otp", **latest})
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        await mock_sms_broadcaster.disconnect(websocket)
    except Exception:
        await mock_sms_broadcaster.disconnect(websocket)


@app.post("/start")
async def start_session(request: Request) -> dict[str, Any]:
    """Initialize a SmallWebRTC session for Pipecat's prebuilt client UI."""
    _require_configured_keys()

    try:
        payload = await request.json()
    except Exception:
        payload = {}

    session_id = str(uuid.uuid4())
    active_sessions[session_id] = payload.get("body", {}) if isinstance(payload, dict) else {}

    response: dict[str, Any] = {"sessionId": session_id}
    if isinstance(payload, dict) and payload.get("enableDefaultIceServers"):
        response["iceConfig"] = {
            "iceServers": [{"urls": ["stun:stun.l.google.com:19302"]}]
        }
    return response


@app.post("/api/offer")
async def offer(
    request: SmallWebRTCRequest,
    background_tasks: BackgroundTasks,
    session_id: str | None = None,
):
    """Handle WebRTC SDP offer/answer exchange and launch a bot pipeline per call."""
    _require_configured_keys()
    resolved_session_id = session_id or str(uuid.uuid4())

    async def webrtc_connection_callback(connection: SmallWebRTCConnection) -> None:
        background_tasks.add_task(_run_bot_session, connection, resolved_session_id)

    return await small_webrtc_handler.handle_web_request(
        request=request,
        webrtc_connection_callback=webrtc_connection_callback,
    )


@app.patch("/api/offer")
async def ice_candidate(request: SmallWebRTCPatchRequest) -> dict[str, str]:
    """Handle trickle ICE candidate updates for an active WebRTC peer connection."""
    logger.debug(f"Received ICE candidate patch for pc_id={request.pc_id}")
    await small_webrtc_handler.handle_patch_request(request)
    return {"status": "success"}


@app.post("/sessions/{session_id}/api/offer")
async def session_offer(
    session_id: str,
    request: SmallWebRTCRequest,
    background_tasks: BackgroundTasks,
):
    """Session-scoped WebRTC offer endpoint used by Pipecat prebuilt UI after /start."""
    if session_id not in active_sessions:
        raise HTTPException(status_code=404, detail="Unknown or expired session_id")
    return await offer(request, background_tasks, session_id=session_id)


@app.patch("/sessions/{session_id}/api/offer")
async def session_ice_candidate(
    session_id: str,
    request: SmallWebRTCPatchRequest,
) -> dict[str, str]:
    """Session-scoped trickle ICE endpoint used by Pipecat prebuilt UI."""
    if session_id not in active_sessions:
        raise HTTPException(status_code=404, detail="Unknown or expired session_id")
    return await ice_candidate(request)


if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        loop="asyncio",
        reload=True,
    )
