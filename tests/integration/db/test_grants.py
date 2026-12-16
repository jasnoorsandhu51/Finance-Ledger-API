"""The API's database role can do exactly what the write path needs, and nothing more.

Connected as ledger_app. Rejections here come from missing privileges, before any
trigger runs, so this layer is proven independently of test_invariants.py.
"""

import json
from typing import LiteralString

import pytest
from psycopg import errors

from tests.pg import Conn, count, create_account, insert_entry, insert_transaction


def test_app_can_run_the_whole_transfer_write_path(app_conn: Conn) -> None:
    funding = app_conn.execute("SELECT id FROM accounts WHERE is_system").fetchone()
    assert funding is not None
    a, b = funding[0], create_account(app_conn)

    # Lock both rows in ascending id order (needs the column-level UPDATE grant).
    locked = app_conn.execute(
        "SELECT id FROM accounts WHERE id IN (%s, %s) ORDER BY id FOR UPDATE", (a, b)
    ).fetchall()
    assert [r[0] for r in locked] == sorted([a, b])

    tx_id = insert_transaction(app_conn)
    insert_entry(app_conn, tx_id, a, -1000)
    insert_entry(app_conn, tx_id, b, 1000)
    app_conn.execute("UPDATE accounts SET balance_cents = balance_cents - 1000 WHERE id = %s", (a,))
    app_conn.execute("UPDATE accounts SET balance_cents = balance_cents + 1000 WHERE id = %s", (b,))
    app_conn.execute(
        "INSERT INTO idempotency_keys"
        " (key, request_hash, response_status, response_body, transaction_id)"
        " VALUES ('key-1', repeat('a', 64), 201, %s, %s)",
        (json.dumps({"id": str(tx_id)}), tx_id),
    )
    app_conn.commit()

    # Purging expired idempotency keys is the one DELETE the app may run.
    app_conn.execute("DELETE FROM idempotency_keys")
    app_conn.commit()

    assert count(app_conn, "entries") == 2
    assert count(app_conn, "idempotency_keys") == 0


@pytest.mark.parametrize(
    "statement",
    [
        # History is append-only.
        "UPDATE entries SET amount_cents = 1",
        "DELETE FROM entries",
        "UPDATE transactions SET description = 'edited'",
        "DELETE FROM transactions",
        "TRUNCATE entries",
        # Accounts: only balance_cents may change, and nothing is deleted.
        "DELETE FROM accounts",
        "UPDATE accounts SET allow_overdraft = true",
        "UPDATE accounts SET name = 'renamed'",
        # A new account cannot start with money or be a system account.
        "INSERT INTO accounts (name, currency, balance_cents) VALUES ('a', 'USD', 100)",
        "INSERT INTO accounts (name, currency, allow_overdraft, is_system)"
        " VALUES ('a', 'EUR', true, true)",
        # No schema changes.
        "CREATE TABLE sneaky (id int)",
    ],
)
def test_app_role_is_denied(app_conn: Conn, statement: LiteralString) -> None:
    with pytest.raises(errors.InsufficientPrivilege):
        app_conn.execute(statement)
