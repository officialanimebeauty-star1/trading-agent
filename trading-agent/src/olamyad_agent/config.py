"""Application settings loaded from environment / .env with pydantic-settings."""

from __future__ import annotations

from enum import Enum

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .risk.models import RiskLimits


class TradingMode(str, Enum):
    """Access modes (ARCHITECTURE.md B3). Default stays SIGNAL; nothing is autonomous by default."""

    ANALYSIS_ONLY = "analysis_only"
    SIGNAL = "signal"
    AUTONOMOUS = "autonomous"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
    )

    app_name: str = "olamyad-agent"
    app_env: str = Field(default="dev")
    database_url: str = "postgresql+psycopg://olamyad:olamyad@localhost:5432/olamyad"
    redis_url: str = "redis://localhost:6379/0"
    mode: TradingMode = TradingMode.SIGNAL
    execution_mode: str = "manual_approval"
    # Single API token required in the X-API-Token header (or Bearer token) for
    # every /api/* endpoint and the /ws live stream. Empty = fail closed.
    api_token: str = ""
    log_level: str = "INFO"
    log_json: bool = False
    risk: RiskLimits = Field(default_factory=RiskLimits)

    @field_validator("execution_mode")
    @classmethod
    def _valid_execution_mode(cls, value: str) -> str:
        allowed = {"manual_approval", "semi_auto", "autonomous"}
        normalized = str(value).strip().lower()
        if normalized not in allowed:
            raise ValueError(f"execution_mode must be one of {sorted(allowed)}")
        return normalized

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() in {"prod", "production"}


def get_settings(**overrides: object) -> Settings:
    """Build settings; overrides are useful in tests and for per-run CLI flags."""
    if not overrides:
        return Settings()
    return Settings(**overrides)  # type: ignore[arg-type]
