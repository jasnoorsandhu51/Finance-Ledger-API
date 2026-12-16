from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]


class Settings(BaseSettings):
    """Process configuration, read from `LEDGER_*` environment variables (and `.env`)."""

    model_config = SettingsConfigDict(
        env_prefix="LEDGER_",
        env_file=".env",
        extra="ignore",  # .env also holds POSTGRES_* vars for docker compose
        frozen=True,
    )

    log_level: LogLevel = "INFO"
    log_json: bool = True


@lru_cache
def get_settings() -> Settings:
    return Settings()
