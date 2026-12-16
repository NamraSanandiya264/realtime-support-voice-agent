"""Pipecat SmallWebRTC real-time voice pipeline with Silero VAD and barge-in."""

from loguru import logger
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import LLMRunFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.services.cartesia.tts import CartesiaTTSService
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.google.llm import GoogleLLMService
from pipecat.transcriptions.language import Language
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat.workers.runner import WorkerRunner

from app.config import Settings, get_settings
from app.pipeline.prompts import GREETING_INSTRUCTION, SUPPORT_SYSTEM_PROMPT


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
    """Run an end-to-end SmallWebRTC voice pipeline for a single caller session."""
    cfg = settings or get_settings()
    missing = cfg.missing_api_keys()
    if missing:
        raise RuntimeError(
            f"Cannot start voice pipeline; missing API key(s): {', '.join(missing)}"
        )

    pc_id = getattr(webrtc_connection, "pc_id", "unknown")
    logger.info(f"Initializing voice pipeline for peer connection {pc_id}")

    # SmallWebRTCTransport handles bidirectional WebRTC audio tracks; VAD lives on
    # LLMUserAggregatorParams in Pipecat 1.x so barge-in fires consistently.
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

    context = LLMContext(
        [
            {
                "role": "system",
                "content": SUPPORT_SYSTEM_PROMPT,
            }
        ]
    )

    # Default UserTurnStrategies enables VADUserTurnStartStrategy(enable_interruptions=True),
    # broadcasting an InterruptionFrame mid-sentence to cancel LLM/TTS and flush output audio.
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(vad_analyzer=vad_analyzer),
    )

    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            user_aggregator,
            llm,
            tts,
            transport.output(),
            assistant_aggregator,
        ]
    )

    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
    )

    # Disable SIGINT interception because Uvicorn/FastAPI owns process signal handling.
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)

    @transport.event_handler("on_client_connected")
    async def on_client_connected(
        _transport: SmallWebRTCTransport,
        connection: SmallWebRTCConnection,
    ) -> None:
        conn_id = getattr(connection, "pc_id", pc_id)
        logger.info(f"WebRTC client connected ({conn_id}); sending initial greeting")
        context.add_message({"role": "developer", "content": GREETING_INSTRUCTION})
        await worker.queue_frames([LLMRunFrame()])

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
