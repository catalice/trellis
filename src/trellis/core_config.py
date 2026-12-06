from __future__ import annotations

import os
from dataclasses import dataclass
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


API_TOKEN_MIN_CHARS = 32   # a guessable token is an open door


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    telegram_allowed_users: frozenset[int]
    anthropic_api_key: str
    anthropic_model: str
    database_url: str
    timezone: ZoneInfo
    trellis_secret_key: str
    groq_api_key: str = ""
    tavily_api_key: str = ""
    guardian_api_key: str = ""
    news_feeds: tuple[str, ...] = ()   # () = the default outlets' feeds (infra_search.DEFAULT_NEWS_FEEDS)
    chat_ttl_hours: int = 0   # 0 = keep chat forever; >0 sweeps messages older than N hours
    marker_hour: int = -1     # local hour for the daily memory-horizon marker; -1 = off
    # Which model provider answers, and its small model for background work
    # (summaries). Credentials are required only for the provider selected.
    model_provider: str = "anthropic"
    small_model: str = "claude-haiku-4-5-20251001"
    # The app's door (core_api). No token, no door. It listens on this machine
    # only unless told otherwise; `api_origins` are the web addresses an app may
    # call it from (none = only an app served from the door's own address).
    api_token: str = ""
    api_host: str = "127.0.0.1"
    api_port: int = 8080
    api_origins: tuple[str, ...] = ()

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
            timezone=ZoneInfo(os.getenv("TRELLIS_TIMEZONE", "UTC")),
            trellis_secret_key=os.getenv("TRELLIS_SECRET_KEY", ""),
            groq_api_key=os.getenv("GROQ_API_KEY", ""),
            tavily_api_key=os.getenv("TAVILY_API_KEY", ""),
            guardian_api_key=os.getenv("GUARDIAN_API_KEY", ""),
            news_feeds=tuple(u.strip() for u in os.getenv("TRELLIS_NEWS_FEEDS", "").split(",") if u.strip()),
            chat_ttl_hours=int(os.getenv("TRELLIS_CHAT_TTL_HOURS", "0") or 0),
            marker_hour=int(os.getenv("TRELLIS_MORNING_MARKER_HOUR", "-1") or -1),
            model_provider=os.getenv("TRELLIS_MODEL_PROVIDER", "anthropic").strip().lower() or "anthropic",
            small_model=os.getenv("TRELLIS_SMALL_MODEL", "claude-haiku-4-5-20251001"),
            api_token=os.getenv("TRELLIS_API_TOKEN", "").strip(),
            api_host=os.getenv("TRELLIS_API_HOST", "127.0.0.1").strip() or "127.0.0.1",
            api_port=int(os.getenv("TRELLIS_API_PORT", "8080") or 8080),
            api_origins=tuple(o.strip().rstrip("/") for o in os.getenv("TRELLIS_API_ORIGINS", "").split(",") if o.strip()),
        )

    def validate(self) -> None:
        if not self.database_url:
            raise ValueError(
                "No database credentials: set POSTGRES_PASSWORD in .env (or a full DATABASE_URL)")
        if not self.telegram_bot_token and not self.api_token:
            # A door is how anyone reaches Trellis; with neither there is nobody to serve.
            raise ValueError("TELEGRAM_BOT_TOKEN is required (or TRELLIS_API_TOKEN, to run with the app's door alone)")
        if self.api_token and len(self.api_token) < API_TOKEN_MIN_CHARS:
            raise ValueError(
                f"TRELLIS_API_TOKEN is too short: {API_TOKEN_MIN_CHARS} characters at least. "
                "Make one with: python -c \"import secrets; print(secrets.token_urlsafe(48))\"")
        if self.api_token and len(self.telegram_allowed_users) != 1:
            raise ValueError(
                "TRELLIS_API_TOKEN is set but TELEGRAM_ALLOWED_USERS does not name one person. "
                "The app's door serves the person named there — it is how Trellis knows whose data this is.")
        if self.model_provider not in MODEL_PROVIDERS:
            raise ValueError(
                f"TRELLIS_MODEL_PROVIDER={self.model_provider!r} is not supported "
                f"(available: {', '.join(MODEL_PROVIDERS)})")
        if self.model_provider == "anthropic" and not self.anthropic_api_key:
            raise ValueError("ANTHROPIC_API_KEY is required")
        if len(self.telegram_allowed_users) > 1:
            # One brain, one life. A second person's notes would land in the
            # first person's profile, context and preferences.
            raise ValueError(
                "TELEGRAM_ALLOWED_USERS names more than one person. Trellis serves "
                "one person per instance — run a separate instance for each.")

    def validate_health(self) -> None:
        if not self.trellis_secret_key.strip():
            raise ValueError("TRELLIS_SECRET_KEY is required for Garmin sync")

