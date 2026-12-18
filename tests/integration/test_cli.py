import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from ledger.cli import app
from ledger.config import Settings
from tests.http import SYSTEM_ACCOUNT_ID, create_account, fund, transfer
from tests.pg import Conn, count, insert_entry, insert_transaction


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


# ---------------------------------------------------------------- reconcile


@pytest.fixture
def alice_and_bob(client: TestClient) -> tuple[int, int]:
    """Two accounts and three transactions, all written through the API."""
    alice = int(create_account(client, name="Alice")["id"])
    bob = int(create_account(client, name="Bob")["id"])
    fund(client, alice, 10_000)
    assert transfer(client, alice, bob, 2_500).status_code == 201
    assert transfer(client, bob, alice, 500).status_code == 201
    return alice, bob


def _reconcile(runner: CliRunner) -> tuple[int, dict[str, Any]]:
    result = runner.invoke(app, ["reconcile"])
    report: dict[str, Any] = json.loads(result.stdout)
    return result.exit_code, report


def test_reconcile_passes_on_a_ledger_written_by_the_api(
    runner: CliRunner, alice_and_bob: tuple[int, int]
) -> None:
    exit_code, report = _reconcile(runner)

    assert exit_code == 0
    assert report == {
        "ok": True,
        "checked": {"accounts": 3, "transactions": 3, "entries": 6},
        "ledger_total_cents": 0,
        "balance_mismatches": [],
        "unbalanced_transactions": [],
    }


def test_reconcile_names_the_account_whose_balance_was_corrupted(
    runner: CliRunner, owner_conn: Conn, alice_and_bob: tuple[int, int]
) -> None:
    _, bob = alice_and_bob
    # The owner role can still UPDATE a balance: exactly the drift reconcile exists to catch.
    owner_conn.execute(
        "UPDATE accounts SET balance_cents = balance_cents + 100 WHERE id = %s", (bob,)
    )
    owner_conn.commit()

    exit_code, report = _reconcile(runner)

    assert exit_code == 1
    assert report["ok"] is False
    assert report["balance_mismatches"] == [
        {"account_id": bob, "balance_cents": 2_100, "entries_cents": 2_000, "diff_cents": 100}
    ]
    assert report["ledger_total_cents"] == 100  # the extra 100 came from nowhere
    assert report["unbalanced_transactions"] == []


def test_reconcile_names_an_unbalanced_transaction(
    runner: CliRunner, owner_conn: Conn, alice_and_bob: tuple[int, int]
) -> None:
    alice, _ = alice_and_bob
    # Only possible with the commit-time check switched off, which only the table owner
    # can do. ALTER TABLE is transactional: the trigger is back on when this commits.
    owner_conn.execute("ALTER TABLE entries DISABLE TRIGGER entries_balanced")
    tx_id = insert_transaction(owner_conn)
    insert_entry(owner_conn, tx_id, SYSTEM_ACCOUNT_ID, -90)
    insert_entry(owner_conn, tx_id, alice, 100)
    owner_conn.execute("ALTER TABLE entries ENABLE TRIGGER entries_balanced")
    # Keep the cached balances in step, so only the transaction itself is wrong.
    owner_conn.execute(
        "UPDATE accounts SET balance_cents = balance_cents + CASE id WHEN %s THEN -90 ELSE 100 END"
        " WHERE id IN (%s, %s)",
        (SYSTEM_ACCOUNT_ID, SYSTEM_ACCOUNT_ID, alice),
    )
    owner_conn.commit()

    exit_code, report = _reconcile(runner)

    assert exit_code == 1
    assert report["unbalanced_transactions"] == [
        {"transaction_id": str(tx_id), "sum_cents": 10, "entry_count": 2}
    ]
    assert report["balance_mismatches"] == []
    assert report["ledger_total_cents"] == 10
