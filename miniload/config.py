"""Application settings loaded from environment variables."""

from __future__ import annotations

from functools import lru_cache
import os

from pydantic_settings import BaseSettings, SettingsConfigDict


def normalize_database_url(url: str) -> str:
    """Ensure Railway/Heroku postgres:// or postgresql:// URLs use psycopg v3 driver."""
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://") and "+psycopg" not in url.split("://", 1)[0]:
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MINILOAD_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database
    database_url: str = "postgresql+psycopg://miniload:miniload@localhost:5432/miniload"

    # Auth (comma-separated)
    api_keys: str = "dev-api-key-change-me"

    # Safety
    allowed_hosts: str = "target,127.0.0.1,localhost"
    ownership_token: str = "miniload-local-owner-token"
    require_ownership_token: bool = True
    max_redirects: int = 5
    verify_timeout_sec: float = 3.0

    # Controller <-> worker coordination
    heartbeat_interval_sec: float = 1.0
    worker_stale_sec: float = 4.0
    command_poll_sec: float = 0.5
    stop_timeout_sec: float = 3.0
    reaper_interval_sec: float = 0.5
    run_grace_sec: float = 3.0

    # LLM analyst (optional; blank uses deterministic offline analyst)
    llm_api_url: str = ""
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_timeout_sec: float = 20.0

    # Client defaults
    controller_url: str = "http://localhost:8000"

    @property
    def normalized_database_url(self) -> str:
        raw = self.database_url
        if "localhost:5432" in raw and os.getenv("DATABASE_URL"):
            raw = os.environ["DATABASE_URL"]
        return normalize_database_url(raw)

    @property
    def api_key_set(self) -> set[str]:
        return {k.strip() for k in self.api_keys.split(",") if k.strip()}

    @property
    def allowed_host_list(self) -> list[str]:
        return [h.strip().lower() for h in self.allowed_hosts.split(",") if h.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
