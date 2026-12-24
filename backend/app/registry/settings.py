"""Application settings loaded from environment variables.

Uses pydantic-settings to provide typed, validated configuration
with sensible defaults for local development.  Environment-specific
overrides (LOG_LEVEL, LOG_FORMAT, DEBUG) are applied automatically
unless the corresponding variable is explicitly set in the environment.
"""

import os
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import UUID

from dotenv import dotenv_values
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.evals.decisions.calibration import ApprovedCalibration


class Environment(str, Enum):
    """Supported runtime environments."""

    DEVELOPMENT = "development"
    STAGING = "staging"
    PRODUCTION = "production"
    TEST = "test"


def _environment_file() -> str:
    """Keep development credentials out of other environments."""
    name = os.environ.get("APP_ENV") or dotenv_values(".env").get("APP_ENV") or Environment.DEVELOPMENT.value
    return f".env.{Environment(name).value}"


class MinerThroughput(BaseModel):
    """Operator-assigned shared capacity for all projects of an organization."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    requests_per_minute: int = Field(ge=1, le=1_000_000, strict=True)
    input_tokens_per_minute: int = Field(ge=1, le=10_000_000_000, strict=True)


class ProviderStatement(BaseModel):
    """Optional external account snapshot for forecast alerts. Never used for admission."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    as_of: AwareDatetime
    resets_at: AwareDatetime
    remaining_usd: float = Field(ge=0)
    other_hourly_usd: float = Field(ge=0)

    @model_validator(mode="after")
    def check_dates(self):
        """Reject an impossible reporting interval."""
        if self.resets_at <= self.as_of:
            raise ValueError("The provider reset must follow the statement timestamp.")
        return self


class Settings(BaseSettings):
    """Central configuration for the PandaProbe service.

    Values are read from environment variables. A `.env.*` file matching
    the current ``APP_ENV`` is loaded automatically when present.
    """

    model_config = SettingsConfigDict(
        env_file=(".env", _environment_file()),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # -- Application ----------------------------------------------------------
    APP_ENV: Environment = Environment.DEVELOPMENT
    PROJECT_NAME: str = "PandaProbe"
    VERSION: str = "0.13.0"
    DESCRIPTION: str = "Open-source agent engineering service"
    DEBUG: bool = False
    ALLOWED_ORIGINS: list[str] = [
        "http://localhost:3000",
        "http://localhost:8000",
    ]

    @field_validator("ALLOWED_ORIGINS", mode="before")
    @classmethod
    def _parse_origins(cls, v: object) -> list[str]:
        """Normalize origins. Env vars must use JSON array format: '["http://..."]'."""
        if isinstance(v, str):
            return [s.strip() for s in v.split(",") if s.strip()]
        return v  # type: ignore[return-value]

    # -- PostgreSQL -----------------------------------------------------------
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = 5432
    POSTGRES_DB: str = "pandaprobe_db"
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: str = Field(default="postgres", repr=False)
    POSTGRES_POOL_SIZE: int = 5
    POSTGRES_MAX_OVERFLOW: int = 5

    def _postgres_url(self, driver: str) -> str:
        # Secret Manager and Compose supply raw credentials. Encode once for
        # SQLAlchemy's URL parser, including literal percent escapes.
        user = quote(self.POSTGRES_USER, safe="")
        password = quote(self.POSTGRES_PASSWORD, safe="")
        return f"postgresql+{driver}://{user}:{password}@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"

    @computed_field(repr=False)  # type: ignore[prop-decorator]
    @property
    def DATABASE_URL(self) -> str:
        """Async database URL for SQLAlchemy (asyncpg driver)."""
        return self._postgres_url("asyncpg")

    @computed_field(repr=False)  # type: ignore[prop-decorator]
    @property
    def DATABASE_URL_SYNC(self) -> str:
        """Sync database URL used by Alembic migrations."""
        return self._postgres_url("psycopg2")

    # -- Redis / Celery -------------------------------------------------------
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 0

    @computed_field  # type: ignore[prop-decorator]
    @property
    def REDIS_URL(self) -> str:
        """Full Redis connection URL."""
        return f"redis://{self.REDIS_HOST}:{self.REDIS_PORT}/{self.REDIS_DB}"

    CELERY_TASK_ALWAYS_EAGER: bool = False
    TRACE_WORKER_REUSE_CONNECTION: bool = True

    # -- Logging --------------------------------------------------------------
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "console"
    LOG_DIR: Path = Path("logs")

    # -- LLM Provider Credentials --------------------------------------------
    # Only set the keys for providers you intend to use.  The service
    # gracefully skips providers whose credentials are absent.
    OPENAI_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""
    GEMINI_API_KEY: str = Field(default="", repr=False)
    GOOGLE_CLOUD_PROJECT: str = ""
    VERTEX_AI_LOCATION: str = "global"

    # -- Evaluation LLM defaults ---------------------------------------------
    # Model identifiers use "<provider>/<model>" for all three operations.
    # e.g. "openai/gpt-4o-mini", "anthropic/claude-3-5-sonnet-20241022",
    # "vertex_ai/gemini-3.5-flash-lite"
    EVAL_LLM_MODEL: str = "vertex_ai/gemini-3.5-flash-lite"
    EVAL_EMBEDDING_MODEL: str = "vertex_ai/text-embedding-004"
    EVAL_EMBEDDING_CACHE_SIZE: int = 2048
    EVAL_DECISION_MODEL: str = "gemini/gemini-decision-2"

    # -- Miner. Plans govern access. Projects opt in through activation.
    # Stable worker secret for project-scoped evidence and scan fingerprints.
    MINER_DIGEST_KEY: str = Field(default="", repr=False)
    MINER_WORKER_CONCURRENCY: int = Field(default=16, ge=1, le=128)
    MINER_WORKER_STALL_GRACE_SECONDS: int = Field(default=300, ge=1)
    MINER_EVIDENCE_BATCH_BYTES: int = Field(default=32 * 1024 * 1024, ge=11 * 1024 * 1024, le=256 * 1024 * 1024)
    MINER_LEASE_SECONDS: int = Field(default=120, ge=5, le=900)
    MINER_CORRECTION_SECONDS: int = Field(default=86400, ge=0)
    MINER_MAX_CORRECTIONS: int = Field(default=1, ge=0, le=20)
    MINER_MAX_ATTEMPTS: int = Field(default=4, ge=1, le=10)
    MINER_PROVIDER_RPM: int = Field(default=12000, ge=0, le=1_000_000)
    MINER_PROVIDER_TPM: int = Field(default=9600000, ge=0, le=10_000_000_000)
    MINER_ORG_RPM: int = Field(default=300, ge=1, le=1_000_000)
    MINER_ORG_TPM: int = Field(default=1000000, ge=1, le=10_000_000_000)
    MINER_ORG_LIMITS: dict[UUID, MinerThroughput] = Field(default_factory=dict)
    MINER_PROVIDER_STATEMENT: ProviderStatement | None = None
    MINER_TRACE_TOKENS: int = Field(default=4000, ge=1)
    MINER_SESSION_TOKENS: int = Field(default=12000, ge=1)
    MINER_TIMEOUT_SECONDS: float = Field(default=30, gt=0, le=180, allow_inf_nan=False)
    MINER_INPUT_NANO_USD: int = 100
    MINER_CALIBRATIONS: tuple[ApprovedCalibration, ...] = ()

    def miner_digest_ready(self) -> bool:
        """Keep persisted scan identities independent of the provider's rotating credential."""
        key = self.MINER_DIGEST_KEY.strip()
        return len(key) >= 32 and key != self.GEMINI_API_KEY.strip()

    def miner_throughput(self, org: UUID) -> MinerThroughput:
        """Resolve shared throughput from deployment terms, never from a client request."""
        return self.MINER_ORG_LIMITS.get(org) or MinerThroughput(
            requests_per_minute=self.MINER_ORG_RPM, input_tokens_per_minute=self.MINER_ORG_TPM
        )

    @field_validator("MINER_CALIBRATIONS")
    @classmethod
    def distinct_calibration_cohorts(cls, curves: tuple[ApprovedCalibration, ...]) -> tuple[ApprovedCalibration, ...]:
        """Disallow ambiguous production calibrations."""
        if len({c.cohort for c in curves}) != len(curves):
            raise ValueError("Only one approved calibration per Miner cohort is allowed.")
        return curves

    # -- Authentication -------------------------------------------------------
    # "supabase" = Supabase Auth (cloud-hosted, uses SUPABASE_URL + anon key)
    # "firebase" = Firebase Admin SDK (uses GOOGLE_CLOUD_PROJECT + ADC)
    AUTH_PROVIDER: str = "supabase"
    AUTH_ENABLED: bool = True
    SUPABASE_URL: str = ""
    SUPABASE_KEY: str = ""

    @property
    def local_development(self) -> bool:
        """Only the server's no-auth development mode uses the local identity."""
        return self.APP_ENV == Environment.DEVELOPMENT and not self.AUTH_ENABLED

    # -- Stripe / Billing -----------------------------------------------------
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""
    STRIPE_STARTUP_PRICE_ID: str = ""

    # -- Email / Resend -------------------------------------------------------
    RESEND_API_KEY: str = ""
    RESEND_FROM: str = ""
    RESEND_FROM_INFO: str = ""
    RESEND_REPLY_TO: str = ""

    # -- CRM / Attio ----------------------------------------------------------
    ATTIO_API_KEY: str = ""
    ATTIO_LIST_ID: str = ""

    # -- PostHog / Product Analytics -------------------------------------------
    POSTHOG_API_KEY: str = ""
    POSTHOG_HOST: str = ""

    # -- Application URLs -----------------------------------------------------
    APP_URL: str = "https://app.pandaprobe.com"

    # -- Rate limiting --------------------------------------------------------
    RATE_LIMIT_DEFAULT: str = "200/minute"

    # -- Environment-aware defaults -------------------------------------------

    def model_post_init(self, __context: Any) -> None:
        """Apply environment-specific defaults after model initialization."""
        self._apply_environment_settings()

    def _apply_environment_settings(self) -> None:
        """Override settings per environment when the env var is not explicitly set."""
        _ENV_DEFAULTS: dict[Environment, dict[str, object]] = {
            Environment.DEVELOPMENT: {
                "DEBUG": True,
                "LOG_LEVEL": "DEBUG",
                "LOG_FORMAT": "console",
            },
            Environment.STAGING: {
                "DEBUG": False,
                "LOG_LEVEL": "INFO",
                "LOG_FORMAT": "json",
            },
            Environment.PRODUCTION: {
                "DEBUG": False,
                "LOG_LEVEL": "WARNING",
                "LOG_FORMAT": "json",
            },
            Environment.TEST: {
                "DEBUG": True,
                "LOG_LEVEL": "DEBUG",
                "LOG_FORMAT": "console",
            },
        }

        for key, value in _ENV_DEFAULTS.get(self.APP_ENV, {}).items():
            if key not in os.environ:
                object.__setattr__(self, key, value)

        if not self.AUTH_ENABLED and self.APP_ENV != Environment.DEVELOPMENT:
            import structlog

            structlog.get_logger().warning(
                "auth_enabled_override",
                message="AUTH_ENABLED=false is only allowed in development. Forcing AUTH_ENABLED=true.",
                app_env=self.APP_ENV.value,
            )
            object.__setattr__(self, "AUTH_ENABLED", True)


settings = Settings()
