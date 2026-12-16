"""FastAPI server exposing SmallWebRTC signaling endpoints and the prebuilt test client."""

import sys
import uuid
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from loguru import logger
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.request_handler import (
    SmallWebRTCPatchRequest,
    SmallWebRTCRequest,
    SmallWebRTCRequestHandler,
)
from pipecat_ai_small_webrtc_prebuilt.frontend import SmallWebRTCPrebuiltUI

from app.config import get_settings
from app.pipeline.bot import run_bot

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
    """Validate configuration on startup and clean up WebRTC peers on shutdown."""
    missing = settings.missing_api_keys()
    if missing:
        logger.warning(
            "Missing or placeholder API keys detected ({}). "
            "Set them in backend/.env before placing a test call.",
            ", ".join(missing),
        )
    else:
        logger.info("All Phase 1 provider API keys loaded.")

    yield

    logger.info("Shutting down SmallWebRTC request handler...")
    active_sessions.clear()
    await small_webrtc_handler.close()


app = FastAPI(
    title="Voice Ops Agent",
    description="Phase 1 real-time WebRTC customer support voice agent.",
    version="0.1.0",
    lifespan=lifespan,
)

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
        "phase": 1,
        "keys_configured": len(missing) == 0,
        "missing_keys": missing,
    }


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
        reload=True,
    )
