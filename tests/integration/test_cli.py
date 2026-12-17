import json

import pytest
from typer.testing import CliRunner

from ledger.cli import app
from ledger.config import Settings
from tests.pg import Conn, count


@pytest.fixture
def runner(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> CliRunner:
    monkeypatch.setenv("LEDGER_DATABASE_URL", settings.database_url.get_secret_value())
    return CliRunner()


def _insert_key(conn: Conn, key: str, age: str) -> None:
    conn.execute(
        "INSERT INTO idempotency_keys (key, request_hash, response_status, response_body,"
        " created_at) VALUES (%s, repeat('a', 64), 201, '{}', now() - %s::interval)",
        (key, age),
    )


def test_purge_deletes_only_keys_older_than_the_cutoff(runner: CliRunner, owner_conn: Conn) -> None:
    _insert_key(owner_conn, "old", "25 hours")
    _insert_key(owner_conn, "older", "30 days")
    _insert_key(owner_conn, "fresh", "23 hours")
    owner_conn.commit()

    result = runner.invoke(app, ["purge-idempotency-keys", "--older-than", "24h"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"deleted": 2, "older_than": "24h"}
    owner_conn.rollback()
    keys = owner_conn.execute("SELECT key FROM idempotency_keys").fetchall()
    assert keys == [("fresh",)]


def test_purge_defaults_to_24h(runner: CliRunner, owner_conn: Conn) -> None:
    _insert_key(owner_conn, "old", "25 hours")
    owner_conn.commit()

    result = runner.invoke(app, ["purge-idempotency-keys"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["deleted"] == 1
    assert count(owner_conn, "idempotency_keys") == 0


def test_purge_rejects_a_bad_duration(runner: CliRunner) -> None:
    result = runner.invoke(app, ["purge-idempotency-keys", "--older-than", "soon"])
    assert result.exit_code == 2
