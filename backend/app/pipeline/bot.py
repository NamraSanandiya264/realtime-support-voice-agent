"""Pipecat SmallWebRTC real-time voice pipeline wired with FlowManager OTP gate."""

import asyncio
from collections import defaultdict
from datetime import UTC, datetime
from functools import wraps
from typing import Any

import deepgram.listen.v1.client as deepgram_v1_client
import deepgram.listen.v1.raw_client as deepgram_raw_client
from loguru import logger
from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.flows import FlowManager
from pipecat.flows.types import NodeEntered
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    CancelFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    FunctionCallInProgressFrame,
    FunctionCallsStartedFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    MetricsFrame,
    TTSSpeakFrame,
    UserStartedSpeakingFrame,
)
from pipecat.metrics.metrics import LLMUsageMetricsData
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.elevenlabs.tts import ElevenLabsTTSService
from pipecat.services.google.llm import GoogleLLMService
from pipecat.transcriptions.language import Language
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat.turns.user_stop import (
    SpeechTimeoutUserTurnStopStrategy,
    TurnAnalyzerUserTurnStopStrategy,
)
from pipecat.turns.user_turn_strategies import (
    StrategyMode,
    UserTurnStrategies,
    UserTurnStrategiesParams,
)
from pipecat.workers.runner import WorkerRunner

from app.config import Settings, get_settings
from app.db.models import CallSession
from app.db.session import async_session_factory
from app.pipeline.flows import create_greet_and_identify_node
from app.pipeline.prompts import WELCOME_GREETING
from app.services.confirmation_service import invalidate_pending_for_session
from app.services.event_bus import agent_desk_bus

DIGIT_COLLECTION_NODES = frozenset({"greet_and_identify", "verify_otp"})

_WAITING_FILLER_PHRASES: tuple[str, ...] = (
    "Just a second while I check that for you.",
    "One moment, still working on that.",
    "Hold on just a moment, I'm still here.",
)


class _DelayedWaitingFillerProcessor(FrameProcessor):
    """Speak a brief non-context filler via TTS if an LLM/tool turn stays silent past delay_secs."""

    _GOODBYE_HINTS: tuple[str, ...] = (
        "thanks for calling",
        "thank you for calling",
        "goodbye",
        "bye!",
        "have a great day",
        "take care",
    )

    def __init__(
        self,
        delay_secs: float = 3.5,
        phrases: tuple[str, ...] = _WAITING_FILLER_PHRASES,
        flow_state: dict | None = None,
    ) -> None:
        super().__init__()
        self._delay_secs = max(0.0, delay_secs)
        self._phrases = phrases or _WAITING_FILLER_PHRASES
        self._flow_state = flow_state if flow_state is not None else {}
        self._phrase_idx = 0
        self._timer_task: asyncio.Task | None = None
        self._filler_sent = False
        self._speech_emitted = False
        self._tool_in_progress = False
        self._suppress_until_user_speech = False
        self._call_ending = False

    def _reset_cycle(self) -> None:
        self._filler_sent = False
        self._speech_emitted = False
        self._tool_in_progress = False

    def _text_signals_goodbye(self, text: str) -> bool:
        lowered = (text or "").strip().lower()
        return any(hint in lowered for hint in self._GOODBYE_HINTS)

    async def _cancel_timer(self) -> None:
        if self._timer_task is not None:
            task = self._timer_task
            self._timer_task = None
            await self.cancel_task(task)

    async def _wait_and_speak(self) -> None:
        try:
            await asyncio.sleep(self._delay_secs)
        except asyncio.CancelledError:
            return
        finally:
            if self._timer_task is asyncio.current_task():
                self._timer_task = None

        if (
            self._speech_emitted
            or self._filler_sent
            or self._suppress_until_user_speech
            or self._call_ending
            or self._flow_state.get("suppress_filler")
            or self._flow_state.get("in_human_handoff")
        ):
            return

        phrase = self._phrases[self._phrase_idx % len(self._phrases)]
        self._phrase_idx += 1
        self._filler_sent = True
        logger.debug(
            f"[WAITING FILLER] Speaking delayed acknowledgement after {self._delay_secs:.1f}s: {phrase!r}"
        )
        # Keep filler out of LLMContext so prompt tokens never grow.
        await self.push_frame(TTSSpeakFrame(text=phrase, append_to_context=False))

    def _maybe_start_timer(self) -> None:
        if (
            self._delay_secs <= 0.0
            or self._timer_task is not None
            or self._filler_sent
            or self._speech_emitted
            or self._suppress_until_user_speech
            or self._call_ending
            or self._flow_state.get("suppress_filler")
            or self._flow_state.get("in_human_handoff")
        ):
            return
        self._timer_task = self.create_task(self._wait_and_speak(), name="waiting_filler_timer")

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, UserStartedSpeakingFrame):
            await self._cancel_timer()
            self._reset_cycle()
            if not (self._call_ending or self._flow_state.get("in_human_handoff")):
                self._suppress_until_user_speech = False
        elif isinstance(frame, (CancelFrame, EndFrame, ErrorFrame, InterruptionFrame)):
            if isinstance(frame, EndFrame):
                self._call_ending = True
            await self._cancel_timer()
            self._reset_cycle()
        elif direction == FrameDirection.DOWNSTREAM:
            if isinstance(frame, LLMFullResponseStartFrame) and not getattr(frame, "skip_tts", False):
                self._maybe_start_timer()
            elif isinstance(frame, (FunctionCallsStartedFrame, FunctionCallInProgressFrame)):
                self._tool_in_progress = True
            elif isinstance(frame, LLMTextFrame) and not getattr(frame, "skip_tts", False) and frame.text.strip():
                await self._cancel_timer()
                self._speech_emitted = True
                self._tool_in_progress = False
                if self._text_signals_goodbye(frame.text):
                    self._suppress_until_user_speech = True
                    self._call_ending = True
            elif isinstance(frame, TTSSpeakFrame):
                await self._cancel_timer()
                self._reset_cycle()
                text = (frame.text or "").strip()
                if (
                    text == WELCOME_GREETING
                    or self._text_signals_goodbye(text)
                    or self._flow_state.get("in_human_handoff")
                ):
                    self._suppress_until_user_speech = True
                if self._text_signals_goodbye(text) or self._flow_state.get("in_human_handoff"):
                    self._call_ending = True
            elif isinstance(frame, LLMFullResponseEndFrame):
                if self._speech_emitted or not self._tool_in_progress:
                    await self._cancel_timer()
                    self._reset_cycle()

        await self.push_frame(frame, direction)

    async def cleanup(self) -> None:
        await self._cancel_timer()
        await super().cleanup()


def _apply_node_turn_timeout(
    speech_timeout_strategy: SpeechTimeoutUserTurnStopStrategy,
    node_name: str,
    digit_timeout_secs: float,
) -> float:
    """Adjust the silence floor per node without rebuilding LocalSmartTurnAnalyzerV3.

    Pipecat 1.18.0 exposes no public setter for ``user_speech_timeout`` after
    strategy initialization, so this single helper updates the internal
    ``_user_speech_timeout`` attribute to wait longer only during digit-collection
    nodes (``greet_and_identify`` and ``verify_otp``) and drop to 0s elsewhere.
    """
    timeout = digit_timeout_secs if node_name in DIGIT_COLLECTION_NODES else 0.0
    speech_timeout_strategy._user_speech_timeout = timeout
    return timeout


class _LLMUsageObserver(BaseObserver):
    """Logs input/output tokens, captures transcripts, enforces read-back guards, and ends handoff."""

    def __init__(
        self,
        pc_id: str,
        flow_state: dict | None = None,
        on_handoff_spoken=None,
    ) -> None:
        super().__init__()
        self._pc_id = pc_id
        self._flow_state = flow_state if flow_state is not None else {}
        self._on_handoff_spoken = on_handoff_spoken
        self.current_node: str = "uninitialized"
        self._seen_frame_ids: set[int] = set()
        self._readback_interrupted: bool = False
        self._assistant_buffer: list[str] = []
        self.requests: int = 0
        self.total_input_tokens: int = 0
        self.total_output_tokens: int = 0
        self.per_node: dict[str, dict[str, int]] = defaultdict(
            lambda: {"requests": 0, "input_tokens": 0, "output_tokens": 0}
        )

    def set_current_node(self, node: str) -> None:
        self.current_node = node

    def _record_transcript(self, role: str, text: str) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        node = self.current_node
        transcript = self._flow_state.setdefault("transcript", [])
        transcript.append(
            {
                "role": role,
                "text": cleaned,
                "node": node,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        if node == "authenticated_support" and role == "assistant":
            self._flow_state["had_support_response"] = True
        sess_id = str(self._flow_state.get("session_id") or self._pc_id)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(
                agent_desk_bus.append_transcript(
                    session_id=sess_id,
                    role=role,
                    text=cleaned,
                    node=node,
                )
            )
        except RuntimeError:
            pass

    def flush_assistant_buffer(self) -> None:
        if not self._assistant_buffer:
            return
        full_text = "".join(self._assistant_buffer).strip()
        self._assistant_buffer.clear()
        if full_text:
            self._record_transcript("assistant", full_text)

    async def on_push_frame(self, data: FramePushed) -> None:
        if not data.first_push:
            return
        frame = data.frame

        if isinstance(frame, TTSSpeakFrame) and getattr(frame, "append_to_context", True):
            self._record_transcript("assistant", frame.text)
        elif isinstance(frame, LLMTextFrame) and not getattr(frame, "skip_tts", False):
            if frame.text:
                self._assistant_buffer.append(frame.text)
        elif isinstance(frame, (LLMFullResponseEndFrame, InterruptionFrame, EndFrame)):
            self.flush_assistant_buffer()

        if self._flow_state.get("in_human_handoff"):
            if isinstance(frame, (BotStartedSpeakingFrame, TTSSpeakFrame)):
                self._flow_state["handoff_bot_started"] = True
            elif isinstance(frame, BotStoppedSpeakingFrame) and self._flow_state.get("handoff_bot_started"):
                if not self._flow_state.get("handoff_end_sent"):
                    self._flow_state["handoff_end_sent"] = True
                    if self._on_handoff_spoken is not None:
                        await self._on_handoff_spoken()

        if self._flow_state.get("in_confirm_action"):
            if isinstance(frame, BotStartedSpeakingFrame):
                self._readback_interrupted = False
            elif isinstance(frame, (UserStartedSpeakingFrame, InterruptionFrame)):
                if not self._flow_state.get("confirm_readback_complete"):
                    self._readback_interrupted = True
                    self._flow_state["confirm_readback_complete"] = False
            elif isinstance(frame, BotStoppedSpeakingFrame):
                if not self._readback_interrupted and not self._flow_state.get("confirm_readback_complete"):
                    self._flow_state["confirm_readback_complete"] = True
                    self._flow_state["confirm_readback_turn_seq"] = int(
                        self._flow_state.get("user_turn_seq", 0)
                    )

        if not isinstance(frame, MetricsFrame):
            return
        if frame.id in self._seen_frame_ids:
            return
        self._seen_frame_ids.add(frame.id)

        for item in frame.data:
            if not isinstance(item, LLMUsageMetricsData):
                continue
            usage = item.value
            in_tok = usage.prompt_tokens
            out_tok = usage.completion_tokens
            tot_tok = usage.total_tokens
            if in_tok == 0 and out_tok == 0 and tot_tok == 0:
                continue

            self.requests += 1
            self.total_input_tokens += in_tok
            self.total_output_tokens += out_tok

            bucket = self.per_node[self.current_node]
            bucket["requests"] += 1
            bucket["input_tokens"] += in_tok
            bucket["output_tokens"] += out_tok

            logger.info(
                f"[LLM USAGE] pc={self._pc_id} node={self.current_node} "
                f"req=#{self.requests} in={in_tok} out={out_tok} total={tot_tok} "
                f"(session_in={self.total_input_tokens} session_out={self.total_output_tokens})"
            )

    def log_summary(self) -> None:
        node_summary = ", ".join(
            f"{node}: reqs={stats['requests']} in={stats['input_tokens']} out={stats['output_tokens']}"
            for node, stats in self.per_node.items()
        )
        logger.info(
            f"[LLM USAGE SUMMARY] pc={self._pc_id} total_reqs={self.requests} "
            f"total_in={self.total_input_tokens} total_out={self.total_output_tokens} "
            f"per_node=[{node_summary}]"
        )
        tool_latencies = list(self._flow_state.get("tool_latencies_ms") or [])
        retrieval_latencies = list(self._flow_state.get("retrieval_latencies_ms") or [])
        avg_tool_ms = round(sum(tool_latencies) / len(tool_latencies), 2) if tool_latencies else 0.0
        avg_ret_ms = (
            round(sum(retrieval_latencies) / len(retrieval_latencies), 2)
            if retrieval_latencies
            else 0.0
        )
        logger.info(
            f"[CALL SUMMARY] pc={self._pc_id} total_reqs={self.requests} "
            f"total_in={self.total_input_tokens} total_out={self.total_output_tokens} "
            f"tool_calls={len(tool_latencies)} avg_tool_ms={avg_tool_ms} "
            f"rag_calls={len(retrieval_latencies)} avg_rag_ms={avg_ret_ms} "
            f"escalations={int(self._flow_state.get('escalations_count', 0))} "
            f"duplicates_blocked={int(self._flow_state.get('duplicates_blocked', 0))}"
        )


class _ElevenLabsTTSWithOpenTimeout(ElevenLabsTTSService):
    """ElevenLabsTTSService with extended open_timeout and brief handshake retry."""

    def __init__(self, *, ws_open_timeout_secs: float = 20.0, **kwargs) -> None:
        self._ws_open_timeout_secs = ws_open_timeout_secs
        super().__init__(**kwargs)

    async def _websocket_connect(self, uri: str, **kwargs):
        kwargs.setdefault("open_timeout", self._ws_open_timeout_secs)
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                return await super()._websocket_connect(uri, **kwargs)
            except (OSError, TimeoutError) as exc:
                last_exc = exc
                if attempt < 2:
                    logger.warning(
                        f"ElevenLabs WebSocket connect failed ({exc}); retrying ({attempt + 1}/2)..."
                    )
                    await asyncio.sleep(0.4)
        assert last_exc is not None
        raise last_exc


def _configure_deepgram_open_timeout(open_timeout_secs: float) -> None:
    """Apply an explicit open_timeout to Deepgram's WebSocket connectors idempotently."""
    for mod in (deepgram_v1_client, deepgram_raw_client):
        target = getattr(mod, "_orig_websockets_client_connect", None)
        if target is None:
            target = mod.websockets_client_connect
            mod._orig_websockets_client_connect = target  # type: ignore[attr-defined]

        @wraps(target)
        def _connect_with_timeout(*args, _target=target, **kwargs):
            kwargs.setdefault("open_timeout", open_timeout_secs)
            return _target(*args, **kwargs)

        mod.websockets_client_connect = _connect_with_timeout  # type: ignore[assignment]


def _build_stt_service(settings: Settings) -> DeepgramSTTService:
    """Create a streaming Deepgram STT service configured for low-latency turns."""
    _configure_deepgram_open_timeout(settings.ws_open_timeout_secs)
    return DeepgramSTTService(
        api_key=settings.deepgram_api_key,
        settings=DeepgramSTTService.Settings(
            model=settings.deepgram_model,
            language=Language.EN,
            interim_results=True,
            endpointing=300,
        ),
    )


_GEMINI_FAILURE_APOLOGY = (
    "Sorry, I'm having a quick connection issue right now. Could you say that again?"
)


def _extract_gemini_http_status(error_msg: str, exc: Exception | None) -> int | None:
    """Detect HTTP 429 or 503 status from a Gemini API exception or error string."""
    code = getattr(exc, "code", None)
    if code in (429, 503):
        return int(code)
    text = f"{error_msg} {exc or ''}"
    if "429" in text or "RESOURCE_EXHAUSTED" in text:
        return 429
    if "503" in text or "UNAVAILABLE" in text:
        return 503
    return None


class _RetryingGoogleLLMService(GoogleLLMService):
    """GoogleLLMService with thinking disabled, 429/503 logging, 1 retry, and fixed apology fallback."""

    def __init__(self, *, flow_state: dict | None = None, **kwargs) -> None:
        self._flow_state = flow_state if flow_state is not None else {}
        super().__init__(**kwargs)

    async def _process_context(self, context: LLMContext):
        if self._flow_state.get("in_human_handoff"):
            await self.push_frame(LLMFullResponseStartFrame())
            await self.push_frame(LLMFullResponseEndFrame())
            return
        await super()._process_context(context)

    async def _stream_response(self, context: LLMContext):
        emitted_any = False
        for attempt in range(2):
            try:
                async for chunk in super()._stream_response(context):
                    emitted_any = True
                    yield chunk
                return
            except Exception as exc:
                status = _extract_gemini_http_status("", exc)
                if status in (429, 503):
                    logger.error(f"[GEMINI HTTP {status}] API error on attempt {attempt + 1}: {exc}")
                if attempt == 0 and not emitted_any and status in (429, 503):
                    await asyncio.sleep(0.4)
                    continue
                raise

    async def push_error(
        self,
        error_msg: str,
        exception: Exception | None = None,
        **kwargs,
    ):
        status = _extract_gemini_http_status(error_msg, exception)
        if status in (429, 503):
            logger.error(f"[GEMINI HTTP {status}] {error_msg}")
        if not self._flow_state.get("in_human_handoff"):
            await self.push_frame(
                TTSSpeakFrame(text=_GEMINI_FAILURE_APOLOGY, append_to_context=False)
            )
        await super().push_error(error_msg=error_msg, exception=exception, **kwargs)


def _build_llm_service(settings: Settings, flow_state: dict | None = None) -> GoogleLLMService:
    """Create Gemini 2.5 Flash LLM with thinking off, 8s idle timeout, 1 retry, and error apology."""
    return _RetryingGoogleLLMService(
        flow_state=flow_state,
        api_key=settings.google_api_key,
        retry_on_timeout=True,
        retry_timeout_secs=5.0,
        stream_idle_timeout_secs=8.0,
        settings=GoogleLLMService.Settings(
            model=settings.google_model,
            temperature=settings.google_temperature,
            thinking=GoogleLLMService.ThinkingConfig(thinking_budget=0),
        ),
    )


def _build_tts_service(settings: Settings) -> ElevenLabsTTSService:
    """Create a streaming ElevenLabs TTS service with extended handshake timeout."""
    return _ElevenLabsTTSWithOpenTimeout(
        ws_open_timeout_secs=settings.ws_open_timeout_secs,
        api_key=settings.elevenlabs_api_key,
        settings=ElevenLabsTTSService.Settings(
            model=settings.elevenlabs_model,
            voice=settings.elevenlabs_voice_id,
            language=Language.EN,
        ),
    )


async def _create_call_session_record(session_id: str) -> None:
    """Persist a new CallSession row cleanly without blocking WebRTC audio."""
    try:
        async with async_session_factory() as db:
            existing = await db.get(CallSession, session_id)
            if existing is None:
                db.add(
                    CallSession(
                        id=session_id,
                        outcome="active",
                        otp_status="not_started",
                        last_node="greet_and_identify",
                        transcript=[],
                    )
                )
                await db.commit()
    except Exception as exc:
        logger.debug(f"CallSession creation skipped for {session_id}: {exc}")


async def _finalize_call_session_record(
    session_id: str,
    flow_state: dict[str, Any],
) -> str:
    """Update CallSession outcome, OTP state, and full transcript on call end."""
    verified = bool(flow_state.get("verified", False))
    in_handoff = bool(flow_state.get("in_human_handoff", False))
    otp_status = str(flow_state.get("otp_status") or ("verified" if verified else "not_started"))
    last_node = str(flow_state.get("last_node") or "greet_and_identify")
    transcript = list(flow_state.get("transcript") or [])
    if not verified:
        transcript = [t for t in transcript if t.get("role") != "tool"]

    if in_handoff:
        outcome = "escalated_to_human"
    elif verified and (flow_state.get("last_transaction_id") or flow_state.get("had_support_response")):
        outcome = "resolved"
    else:
        outcome = "dropped"

    try:
        async with async_session_factory() as db:
            call_sess = await db.get(CallSession, session_id)
            if call_sess is None:
                call_sess = CallSession(id=session_id)
                db.add(call_sess)
            elif call_sess.outcome == "escalated_to_human":
                outcome = "escalated_to_human"

            call_sess.ended_at = datetime.now(UTC)
            call_sess.outcome = outcome
            call_sess.otp_status = otp_status
            call_sess.last_node = last_node
            call_sess.caller_reason = flow_state.get("caller_reason")
            call_sess.customer_id = flow_state.get("customer_id") if verified else None
            call_sess.transcript = transcript
            await db.commit()
    except Exception as exc:
        logger.debug(f"CallSession finalization skipped for {session_id}: {exc}")

    return outcome


async def run_bot(
    webrtc_connection: SmallWebRTCConnection,
    settings: Settings | None = None,
) -> None:
    """Run an end-to-end SmallWebRTC voice pipeline gated by Pipecat Flows."""
    cfg = settings or get_settings()
    missing = cfg.missing_api_keys()
    if missing:
        raise RuntimeError(
            f"Cannot start voice pipeline; missing API key(s): {', '.join(missing)}"
        )

    pc_id = getattr(webrtc_connection, "pc_id", "unknown")
    logger.info(f"Initializing Phase 2 voice pipeline for peer connection {pc_id}")

    transport = SmallWebRTCTransport(
        webrtc_connection=webrtc_connection,
        params=TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
        ),
    )

    flow_state: dict = {
        "session_id": pc_id,
        "verified": False,
        "track_readback_events": True,
        "confirm_readback_complete": True,
        "confirm_readback_turn_seq": 0,
        "user_turn_seq": 0,
        "in_confirm_action": False,
        "in_human_handoff": False,
        "suppress_filler": False,
        "handoff_bot_started": False,
        "handoff_end_sent": False,
        "last_node": "greet_and_identify",
        "otp_status": "not_started",
        "had_support_response": False,
        "transcript": [],
        "attempted_actions": [],
        "tool_latencies_ms": [],
        "retrieval_latencies_ms": [],
        "escalations_count": 0,
        "duplicates_blocked": 0,
    }

    stt = _build_stt_service(cfg)
    llm = _build_llm_service(cfg, flow_state=flow_state)
    tts = _build_tts_service(cfg)

    vad_analyzer = SileroVADAnalyzer(
        params=VADParams(
            confidence=cfg.vad_confidence,
            start_secs=cfg.vad_start_secs,
            stop_secs=cfg.vad_stop_secs,
            min_volume=cfg.vad_min_volume,
        )
    )

    speech_timeout_strategy = SpeechTimeoutUserTurnStopStrategy(
        user_speech_timeout=cfg.digit_turn_timeout_secs
    )
    user_turn_strategies = UserTurnStrategies(
        stop=[
            TurnAnalyzerUserTurnStopStrategy(turn_analyzer=LocalSmartTurnAnalyzerV3()),
            speech_timeout_strategy,
        ]
    )

    context = LLMContext()
    context_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            vad_analyzer=vad_analyzer,
            user_turn_strategies=user_turn_strategies,
            user_turn_strategies_params=UserTurnStrategiesParams(
                stop_mode=StrategyMode.ALL
            ),
        ),
    )

    waiting_filler = _DelayedWaitingFillerProcessor(
        delay_secs=cfg.waiting_filler_delay_secs,
        flow_state=flow_state,
    )

    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            context_aggregator.user(),
            llm,
            waiting_filler,
            tts,
            transport.output(),
            context_aggregator.assistant(),
        ]
    )

    handoff_fallback_task: asyncio.Task | None = None

    async def _end_after_handoff_spoken() -> None:
        nonlocal handoff_fallback_task
        if handoff_fallback_task is not None and not handoff_fallback_task.done():
            handoff_fallback_task.cancel()
        logger.info(f"[HUMAN HANDOFF] Handoff announcement finished for pc={pc_id}; ending call.")
        await worker.queue_frame(EndFrame())

    usage_observer = _LLMUsageObserver(
        pc_id=pc_id,
        flow_state=flow_state,
        on_handoff_spoken=_end_after_handoff_spoken,
    )

    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
        observers=[usage_observer],
        setup_timeout_secs=max(40.0, cfg.ws_open_timeout_secs * 2),
        start_timeout_secs=max(40.0, cfg.ws_open_timeout_secs * 2),
    )

    flow_manager = FlowManager(
        worker=worker,
        llm=llm,
        context_aggregator=context_aggregator,
        transport=transport,
    )
    flow_manager.state.update(flow_state)
    # Share exact state dict across FlowManager, LLM, waiting filler, and observer.
    flow_state = flow_manager.state
    usage_observer._flow_state = flow_state
    waiting_filler._flow_state = flow_state
    llm._flow_state = flow_state

    async def _handoff_safety_timeout() -> None:
        await asyncio.sleep(12.0)
        if flow_manager.state.get("in_human_handoff") and not flow_manager.state.get("handoff_end_sent"):
            flow_manager.state["handoff_end_sent"] = True
            logger.warning(f"[HUMAN HANDOFF] Timeout waiting for BotStoppedSpeaking on pc={pc_id}; ending call.")
            await worker.queue_frame(EndFrame())

    @context_aggregator.user().event_handler("on_user_turn_stopped")
    async def on_user_turn_stopped(_aggregator, _strategy, message) -> None:
        flow_manager.state["user_turn_seq"] = int(flow_manager.state.get("user_turn_seq", 0)) + 1
        user_text = (getattr(message, "content", None) or "").strip()
        if user_text:
            usage_observer._record_transcript("user", user_text)

    @flow_manager.event_handler("on_node_entered")
    async def on_node_entered(_fm: FlowManager, entered: NodeEntered) -> None:
        nonlocal handoff_fallback_task
        usage_observer.set_current_node(entered.node)
        flow_manager.state["last_node"] = entered.node
        flow_manager.state["in_confirm_action"] = entered.node == "confirm_action"
        if entered.node == "confirm_action":
            usage_observer._readback_interrupted = False
        if entered.node == "human_handoff":
            flow_manager.state["in_human_handoff"] = True
            flow_manager.state["suppress_filler"] = True
            if handoff_fallback_task is None:
                handoff_fallback_task = asyncio.create_task(_handoff_safety_timeout())
        applied_timeout = _apply_node_turn_timeout(
            speech_timeout_strategy,
            entered.node,
            cfg.digit_turn_timeout_secs,
        )
        verified_now = bool(flow_manager.state.get("verified", False))
        asyncio.create_task(
            agent_desk_bus.update_node(
                session_id=str(flow_manager.state.get("session_id") or pc_id),
                node=entered.node,
                otp_status=str(flow_manager.state.get("otp_status") or "not_started"),
                customer_name=(flow_manager.state.get("customer_name") if verified_now else None),
                awaiting_confirmation=(entered.node == "confirm_action"),
            )
        )
        logger.info(
            f"[FLOW NODE] pc={pc_id} entered={entered.node} "
            f"prev={entered.previous_node} digit_timeout={applied_timeout}s"
        )

    # Disable SIGINT interception because Uvicorn/FastAPI owns process signal handling.
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)

    flow_initialized = False

    @transport.event_handler("on_client_connected")
    async def on_client_connected(
        _transport: SmallWebRTCTransport,
        connection: SmallWebRTCConnection,
    ) -> None:
        nonlocal flow_initialized
        if flow_initialized:
            return
        flow_initialized = True
        conn_id = getattr(connection, "pc_id", pc_id)
        flow_manager.state["session_id"] = conn_id
        logger.info(f"WebRTC client connected ({conn_id}); starting flow at greet_and_identify")
        await _create_call_session_record(conn_id)
        await agent_desk_bus.start_call(
            session_id=conn_id,
            mock_sms_enabled=bool(cfg.enable_debug_endpoints and cfg.enable_mock_sms),
        )
        await flow_manager.initialize(create_greet_and_identify_node())

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(
        _transport: SmallWebRTCTransport,
        connection: SmallWebRTCConnection,
    ) -> None:
        conn_id = getattr(connection, "pc_id", pc_id)
        logger.info(f"WebRTC client disconnected ({conn_id}); stopping pipeline")
        try:
            await invalidate_pending_for_session(str(flow_manager.state.get("session_id") or conn_id))
        except Exception as exc:
            logger.debug(f"Disconnect confirmation cleanup skipped: {type(exc).__name__}")
        await runner.cancel()

    try:
        await runner.run()
    except Exception:
        logger.exception(f"Voice pipeline crashed for connection {pc_id}")
        await runner.cancel()
        raise
    finally:
        if handoff_fallback_task is not None and not handoff_fallback_task.done():
            handoff_fallback_task.cancel()
        usage_observer.flush_assistant_buffer()
        final_sess_id = str(flow_manager.state.get("session_id") or pc_id)
        try:
            await invalidate_pending_for_session(final_sess_id)
        except Exception:
            pass
        final_outcome = await _finalize_call_session_record(final_sess_id, flow_manager.state)
        await agent_desk_bus.end_call(session_id=final_sess_id, outcome=final_outcome)
        usage_observer.log_summary()
