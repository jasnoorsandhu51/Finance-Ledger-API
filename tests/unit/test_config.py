import pytest
from pydantic import ValidationError

from ledger.config import Settings

URL = "postgresql+psycopg://ledger_app:secret@db:5432/ledger"


@pytest.fixture(autouse=True)
def _database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEDGER_DATABASE_URL", URL)


def test_reads_prefixed_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEDGER_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("LEDGER_LOG_JSON", "false")
    s = Settings(_env_file=None)
    assert s.log_level == "DEBUG"
    assert s.log_json is False


def test_rejects_unknown_log_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEDGER_LOG_LEVEL", "LOUD")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_database_url_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LEDGER_DATABASE_URL")
    with pytest.raises(ValidationError, match="database_url"):
        Settings(_env_file=None)


def test_database_url_is_not_shown_in_repr() -> None:
    s = Settings(_env_file=None)
    assert s.database_url.get_secret_value() == URL
    assert "secret" not in repr(s)


def test_db_timeouts_have_defaults_and_must_be_positive(monkeypatch: pytest.MonkeyPatch) -> None:
    s = Settings(_env_file=None)
    assert (s.db_lock_timeout_ms, s.db_statement_timeout_ms) == (5_000, 10_000)
    monkeypatch.setenv("LEDGER_DB_LOCK_TIMEOUT_MS", "0")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
