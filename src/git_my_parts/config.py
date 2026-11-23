"""Application configuration powered by Pydantic Settings."""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables and optional .env file."""

    model_config = SettingsConfigDict(
        env_prefix="GMP_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    github_token: str = Field(default="", validation_alias="GITHUB_TOKEN")
    gemini_api_key: str = Field(default="", validation_alias="GEMINI_API_KEY")
    telegram_bot_token: str = Field(default="", validation_alias="TELEGRAM_BOT_TOKEN")

    db_path: Path = Field(default=Path("data/parts_catalog.db"))
    cache_dir: Path = Field(default=Path(".cache/raw_files"))
    cache_max_mb: int = Field(default=200, ge=1)
    busy_timeout_ms: int = Field(default=5000, ge=100)

    log_level: str = Field(default="INFO")
    mcp_bearer_token: str = Field(default="")
    web_admin_token: str = Field(default="")
    server_host: str = Field(default="127.0.0.1")
    server_port: int = Field(default=8765, ge=1, le=65535)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached singleton Settings instance."""
    return Settings()
