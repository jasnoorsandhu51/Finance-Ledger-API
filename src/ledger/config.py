from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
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

    # The API connects as ledger_app, never as the owner role.
    database_url: SecretStr
    # Applied per transaction with SET LOCAL (see db.py). Milliseconds.
    db_lock_timeout_ms: int = Field(default=5_000, gt=0)
    db_statement_timeout_ms: int = Field(default=10_000, gt=0)
    # How long opening a new connection may take before it fails. Seconds.
    db_connect_timeout_s: int = Field(default=5, gt=0)

    log_level: LogLevel = "INFO"
    log_json: bool = True


@lru_cache
def get_settings() -> Settings:
    return Settings()


class MigrationSettings(BaseSettings):
    """Owner-role credentials, read only by alembic. The API process never loads these."""

    model_config = SettingsConfigDict(
        env_prefix="LEDGER_", env_file=".env", extra="ignore", frozen=True
    )

    owner_database_url: SecretStr
