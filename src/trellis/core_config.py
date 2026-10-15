from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv


# Providers a connector exists for. Adding one = a connector module + a branch in
# core_main.build_model; nothing above the model boundary changes.
MODEL_PROVIDERS = ("anthropic",)


def database_dsn() -> str:
    """How to reach Postgres. An explicit DATABASE_URL wins. Otherwise the DSN is
    built from parts, so the install's own POSTGRES_PASSWORD works whatever
    characters it holds — a password pasted into a URL breaks on '/', '%' or '@'.
    There is no default password: no credentials, no connection string."""
    url = os.getenv("DATABASE_URL", "").strip()
    if url:
        return url
    password = os.getenv("POSTGRES_PASSWORD", "")
    if not password:
        return ""
    from psycopg2.extensions import make_dsn
    return make_dsn(
        host=os.getenv("POSTGRES_HOST", "localhost"),
        port=os.getenv("POSTGRES_PORT", "5433"),      # the port compose publishes to this machine
        dbname=os.getenv("POSTGRES_DB", "trellis"),
        user=os.getenv("POSTGRES_USER", "trellis"),
        password=password,
    )


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    telegram_allowed_users: frozenset[int]
    anthropic_api_key: str
    anthropic_model: str
    database_url: str
    obsidian_vault: Path
    timezone: ZoneInfo
    health_worker_url: str
    health_worker_secret: str
    trellis_secret_key: str
    groq_api_key: str = ""
    tavily_api_key: str = ""
    guardian_api_key: str = ""
    chat_ttl_hours: int = 0   # 0 = keep chat forever; >0 sweeps messages older than N hours
    marker_hour: int = -1     # local hour for the daily memory-horizon marker; -1 = off
    # Which model provider answers, and its small model for background work
    # (summaries). Credentials are required only for the provider selected.
    model_provider: str = "anthropic"
    small_model: str = "claude-haiku-4-5-20251001"

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        allowed = frozenset(
            int(value.strip())
            for value in os.getenv("TELEGRAM_ALLOWED_USERS", "").split(",")
            if value.strip()
        )
        return cls(
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            telegram_allowed_users=allowed,
            anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", ""),
            anthropic_model=os.getenv(
                "ANTHROPIC_MODEL",
                "claude-sonnet-5-5",
            ),
            database_url=database_dsn(),
            obsidian_vault=Path(
                os.getenv("OBSIDIAN_VAULT", "./vault")
            ).expanduser(),
            timezone=ZoneInfo(os.getenv("TRELLIS_TIMEZONE", "UTC")),
            health_worker_url=os.getenv(
                "HEALTH_WORKER_URL",
                "http://health-worker:8001",
            ),
            health_worker_secret=os.getenv("HEALTH_WORKER_SECRET", ""),
            trellis_secret_key=os.getenv("TRELLIS_SECRET_KEY", ""),
            groq_api_key=os.getenv("GROQ_API_KEY", ""),
            tavily_api_key=os.getenv("TAVILY_API_KEY", ""),
            guardian_api_key=os.getenv("GUARDIAN_API_KEY", ""),
            chat_ttl_hours=int(os.getenv("TRELLIS_CHAT_TTL_HOURS", "0") or 0),
            marker_hour=int(os.getenv("TRELLIS_MORNING_MARKER_HOUR", "-1") or -1),
            model_provider=os.getenv("TRELLIS_MODEL_PROVIDER", "anthropic").strip().lower() or "anthropic",
            small_model=os.getenv("TRELLIS_SMALL_MODEL", "claude-haiku-4-5-20251001"),
        )

    def validate(self) -> None:
        if not self.database_url:
            raise ValueError(
                "No database credentials: set POSTGRES_PASSWORD in .env (or a full DATABASE_URL)")
        if not self.telegram_bot_token:
            raise ValueError("TELEGRAM_BOT_TOKEN is required")
        if self.model_provider not in MODEL_PROVIDERS:
            raise ValueError(
                f"TRELLIS_MODEL_PROVIDER={self.model_provider!r} is not supported "
                f"(available: {', '.join(MODEL_PROVIDERS)})")
        if self.model_provider == "anthropic" and not self.anthropic_api_key:
            raise ValueError("ANTHROPIC_API_KEY is required")
        if not self.obsidian_vault.is_dir():
            raise ValueError(f"Obsidian vault does not exist: {self.obsidian_vault}")
        if len(self.telegram_allowed_users) > 1:
            # One vault, one set of Brain pages, one life. A second person's
            # notes would be projected into the first person's vault.
            raise ValueError(
                "TELEGRAM_ALLOWED_USERS names more than one person. Trellis serves "
                "one person per instance — run a separate instance for each.")

    def validate_health(self) -> None:
        if not self.health_worker_url.strip():
            raise ValueError("HEALTH_WORKER_URL is required for Garmin sync")
        if not self.health_worker_secret.strip():
            raise ValueError("HEALTH_WORKER_SECRET is required for Garmin sync")
        if not self.trellis_secret_key.strip():
            raise ValueError("TRELLIS_SECRET_KEY is required for Garmin sync")

