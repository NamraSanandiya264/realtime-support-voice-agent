"""Pipecat SmallWebRTC real-time voice pipeline wired with FlowManager OTP gate."""

import asyncio
from collections import defaultdict

from loguru import logger
from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.flows import FlowManager
from pipecat.flows.types import NodeEntered
from pipecat.frames.frames import (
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
from pipecat.services.cartesia.tts import CartesiaTTSService
from pipecat.services.deepgram.stt import DeepgramSTTService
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
from app.pipeline.flows import create_greet_and_identify_node

DIGIT_COLLECTION_NODES = frozenset({"greet_and_identify", "verify_otp"})

_WAITING_FILLER_PHRASES: tuple[str, ...] = (
    "Just a second while I check that for you.",
    "One moment, still working on that.",
    "Hold on just a moment, I'm still here.",
)


class _DelayedWaitingFillerProcessor(FrameProcessor):
    """Speak a brief non-context filler via TTS if an LLM/tool turn stays silent past delay_secs."""

    def __init__(
        self,
        delay_secs: float = 2.5,
        phrases: tuple[str, ...] = _WAITING_FILLER_PHRASES,
    ) -> None:
        super().__init__()
        self._delay_secs = max(0.0, delay_secs)
        self._phrases = phrases or _WAITING_FILLER_PHRASES
        self._phrase_idx = 0
        self._timer_task: asyncio.Task | None = None
        self._filler_sent = False
        self._speech_emitted = False
        self._tool_in_progress = False

    def _reset_cycle(self) -> None:
        self._filler_sent = False
        self._speech_emitted = False
        self._tool_in_progress = False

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

        if self._speech_emitted or self._filler_sent:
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
        ):
            return
        self._timer_task = self.create_task(self._wait_and_speak(), name="waiting_filler_timer")

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, (CancelFrame, EndFrame, ErrorFrame, UserStartedSpeakingFrame, InterruptionFrame)):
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
            elif isinstance(frame, TTSSpeakFrame):
                await self._cancel_timer()
                self._reset_cycle()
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
    """Logs input/output tokens and request counts per Flow node, counting each MetricsFrame once."""

    def __init__(self, pc_id: str) -> None:
        super().__init__()
        self._pc_id = pc_id
        self.current_node: str = "uninitialized"
        self._seen_frame_ids: set[int] = set()
        self.requests: int = 0
        self.total_input_tokens: int = 0
        self.total_output_tokens: int = 0
        self.per_node: dict[str, dict[str, int]] = defaultdict(
            lambda: {"requests": 0, "input_tokens": 0, "output_tokens": 0}
        )

    def set_current_node(self, node: str) -> None:
        self.current_node = node

    async def on_push_frame(self, data: FramePushed) -> None:
        if not data.first_push:
            return
        frame = data.frame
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


def _build_stt_service(settings: Settings) -> DeepgramSTTService:
    """Create a streaming Deepgram STT service configured for low-latency turns."""
    return DeepgramSTTService(
        api_key=settings.deepgram_api_key,
        settings=DeepgramSTTService.Settings(
            model=settings.deepgram_model,
            language=Language.EN,
            interim_results=True,
            endpointing=300,
        ),
    )


def _build_llm_service(settings: Settings) -> GoogleLLMService:
    """Create a streaming Google Gemini LLM service."""
    return GoogleLLMService(
        api_key=settings.google_api_key,
        settings=GoogleLLMService.Settings(
            model=settings.google_model,
            temperature=settings.google_temperature,
        ),
    )


def _build_tts_service(settings: Settings) -> CartesiaTTSService:
    """Create a streaming Cartesia TTS service with word-level timestamps."""
    return CartesiaTTSService(
        api_key=settings.cartesia_api_key,
        settings=CartesiaTTSService.Settings(
            model=settings.cartesia_model,
            voice=settings.cartesia_voice_id,
            language=Language.EN,
        ),
    )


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

    stt = _build_stt_service(cfg)
    llm = _build_llm_service(cfg)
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

    waiting_filler = _DelayedWaitingFillerProcessor(delay_secs=cfg.waiting_filler_delay_secs)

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

    usage_observer = _LLMUsageObserver(pc_id=pc_id)

    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
        observers=[usage_observer],
    )

    flow_manager = FlowManager(
        worker=worker,
        llm=llm,
        context_aggregator=context_aggregator,
        transport=transport,
    )

    @flow_manager.event_handler("on_node_entered")
    async def on_node_entered(_fm: FlowManager, entered: NodeEntered) -> None:
        usage_observer.set_current_node(entered.node)
        applied_timeout = _apply_node_turn_timeout(
            speech_timeout_strategy,
            entered.node,
            cfg.digit_turn_timeout_secs,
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
        logger.info(f"WebRTC client connected ({conn_id}); starting flow at greet_and_identify")
        await flow_manager.initialize(create_greet_and_identify_node())

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(
        _transport: SmallWebRTCTransport,
        connection: SmallWebRTCConnection,
    ) -> None:
        conn_id = getattr(connection, "pc_id", pc_id)
        logger.info(f"WebRTC client disconnected ({conn_id}); stopping pipeline")
        await runner.cancel()

    try:
        await runner.run()
    except Exception:
        logger.exception(f"Voice pipeline crashed for connection {pc_id}")
        await runner.cancel()
        raise
    finally:
        usage_observer.log_summary()
