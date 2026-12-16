import pytest
from pydantic import ValidationError

from ledger.config import Settings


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
