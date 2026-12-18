"""Application configuration loaded from environment variables and .env."""

from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    """Runtime settings for Phase 1 WebRTC voice pipeline and FastAPI server."""

    model_config = SettingsConfigDict(
        env_file=(BACKEND_DIR / ".env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Required AI provider credentials
    deepgram_api_key: str = Field(default="", description="Deepgram STT API key")
    google_api_key: str = Field(default="", description="Google Gemini API key")
    elevenlabs_api_key: str = Field(default="", description="ElevenLabs TTS API key")

    # Service model defaults
    deepgram_model: str = Field(default="nova-3", description="Deepgram streaming model")
    google_model: str = Field(default="gemini-2.5-flash", description="Google Gemini model")
    google_temperature: float = Field(default=0.4, ge=0.0, le=2.0)
    elevenlabs_model: str = Field(default="eleven_flash_v2_5", description="ElevenLabs TTS model")
    elevenlabs_voice_id: str = Field(
        default="EXAVITQu4vr4xnSDxMaL",
        description="ElevenLabs voice ID",
    )

    # Silero VAD & turn-taking parameters
    vad_confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    vad_start_secs: float = Field(default=0.2, ge=0.0)
    vad_stop_secs: float = Field(default=0.2, ge=0.0)
    vad_min_volume: float = Field(default=0.6, ge=0.0, le=1.0)
    digit_turn_timeout_secs: float = Field(
        default=1.0,
        ge=0.0,
        description="Extra silence floor (seconds) while collecting phone digits or OTP",
    )
    waiting_filler_delay_secs: float = Field(
        default=3.5,
        ge=0.0,
        description="Seconds of LLM silence before speaking a brief acknowledgement filler (0 disables)",
    )
    ws_open_timeout_secs: float = Field(
        default=20.0,
        gt=0.0,
        description="WebSocket opening handshake timeout (seconds) for Deepgram STT and ElevenLabs TTS",
    )

    # FastAPI / Uvicorn server configuration
    host: str = Field(default="0.0.0.0")
    port: int = Field(default=7860, ge=1, le=65535)
    log_level: str = Field(default="INFO")
    allowed_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"],
        description="CORS allowed frontend origins",
    )

    # PostgreSQL, Redis & OTP settings (Phase 2)
    database_url: str = Field(
        default="postgresql+asyncpg://postgres:postgres@localhost:5432/voice_ops",
        description="Async SQLAlchemy PostgreSQL connection URL",
    )
    redis_url: str = Field(
        default="redis://localhost:6379/0",
        description="Redis connection URL for OTP state",
    )
    otp_ttl_seconds: int = Field(
        default=300,
        ge=30,
        description="OTP expiration time-to-live in seconds",
    )

    # Phase 3 RAG, business rules, auth/OTP hardening & safety defaults
    rag_enabled: bool = Field(default=True)
    embedding_model: str = Field(default="BAAI/bge-small-en-v1.5")
    embedding_dimensions: int = Field(default=384, ge=1)
    rag_top_k: int = Field(default=2, ge=1, le=5)
    rag_similarity_threshold: float = Field(default=0.65, ge=0.0, le=1.0)
    rag_context_max_tokens: int = Field(default=300, ge=50)
    rag_timeout_seconds: float = Field(default=2.0, gt=0.0)
    rag_chunk_max_tokens: int = Field(default=250, ge=50)
    rag_chunk_overlap_tokens: int = Field(default=40, ge=0)

    default_currency: str = Field(default="INR", min_length=3, max_length=3)
    policy_version: str = Field(default="1.0")
    return_window_days: int = Field(default=14, ge=1)
    refund_window_days: int = Field(default=14, ge=1)
    damage_report_window_hours: int = Field(default=48, ge=1)
    max_auto_refund_amount: Decimal = Field(default=Decimal("5000.00"), gt=0)
    refund_processing_min_days: int = Field(default=5, ge=1)
    refund_processing_max_days: int = Field(default=7, ge=1)
    return_pickup_min_days: int = Field(default=2, ge=1)
    return_pickup_max_days: int = Field(default=3, ge=1)

    action_confirmation_ttl_seconds: int = Field(default=120, ge=10)
    auth_session_ttl_seconds: int = Field(default=1800, ge=60)
    otp_max_attempts_per_call: int = Field(default=2, ge=1)
    otp_max_failures_per_hour: int = Field(default=5, ge=1)
    otp_lockout_window_seconds: int = Field(default=3600, ge=60)
    otp_rate_limit_max_requests: int = Field(default=3, ge=1)
    otp_rate_limit_window_seconds: int = Field(default=900, ge=60)

    payment_provider: str = Field(default="mock")
    logistics_provider: str = Field(default="mock")

    enable_debug_endpoints: bool = Field(default=False)
    enable_mock_sms: bool = Field(default=False)

    def missing_api_keys(self) -> list[str]:
        """Return environment variable names that are unset or still placeholders."""
        required = {
            "DEEPGRAM_API_KEY": self.deepgram_api_key,
            "GOOGLE_API_KEY": self.google_api_key,
            "ELEVENLABS_API_KEY": self.elevenlabs_api_key,
        }
        missing: list[str] = []
        for env_name, value in required.items():
            cleaned = value.strip()
            if not cleaned or cleaned.startswith("your_"):
                missing.append(env_name)
        return missing


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
