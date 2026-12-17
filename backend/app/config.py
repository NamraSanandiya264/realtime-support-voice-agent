"""Application configuration loaded from environment variables and .env."""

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
    cartesia_api_key: str = Field(default="", description="Cartesia TTS API key")

    # Service model defaults
    deepgram_model: str = Field(default="nova-3", description="Deepgram streaming model")
    google_model: str = Field(default="gemini-2.5-flash", description="Google Gemini model")
    google_temperature: float = Field(default=0.4, ge=0.0, le=2.0)
    cartesia_model: str = Field(default="sonic-3.6", description="Cartesia TTS model")
    cartesia_voice_id: str = Field(
        default="71a7ad14-091c-4e8e-a314-022ece01c121",
        description="Cartesia voice UUID",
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
        default=2.5,
        ge=0.0,
        description="Seconds of LLM silence before speaking a brief acknowledgement filler (0 disables)",
    )

    # FastAPI / Uvicorn server configuration
    host: str = Field(default="0.0.0.0")
    port: int = Field(default=7860, ge=1, le=65535)
    log_level: str = Field(default="INFO")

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

    def missing_api_keys(self) -> list[str]:
        """Return environment variable names that are unset or still placeholders."""
        required = {
            "DEEPGRAM_API_KEY": self.deepgram_api_key,
            "GOOGLE_API_KEY": self.google_api_key,
            "CARTESIA_API_KEY": self.cartesia_api_key,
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
