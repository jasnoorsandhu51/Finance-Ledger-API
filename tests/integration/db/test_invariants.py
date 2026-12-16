"""Postgres itself rejects every ledger-invariant violation.

These tests bypass the application and connect as the table owner, which holds every
privilege. Anything rejected here is rejected by a constraint or trigger, not by grants.
"""

from typing import LiteralString

import pytest
from psycopg import errors

from tests.pg import (
    Conn,
    count,
    create_account,
    insert_entry,
    insert_transaction,
    post_transaction,
)


def test_seed_creates_one_usd_funding_account(owner_conn: Conn) -> None:
    rows = owner_conn.execute(
        "SELECT currency, allow_overdraft, is_system, balance_cents FROM accounts"
    ).fetchall()
    assert rows == [("USD", True, True, 0)]


# ---------------------------------------------------------------- append-only history


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE entries SET amount_cents = amount_cents * 2",
        "DELETE FROM entries",
        "UPDATE transactions SET description = 'edited'",
        "DELETE FROM transactions",
        "DELETE FROM entries WHERE false",  # statement-level: rejected even if no row matches
    ],
)
def test_history_cannot_be_rewritten(owner_conn: Conn, statement: LiteralString) -> None:
    a, b = create_account(owner_conn), create_account(owner_conn)
    post_transaction(owner_conn, [(a, -500), (b, 500)])
    owner_conn.commit()

    with pytest.raises(errors.RaiseException, match="is append-only"):
        owner_conn.execute(statement)
    owner_conn.rollback()

    assert count(owner_conn, "transactions") == 1
    assert count(owner_conn, "entries") == 2


# ---------------------------------------------------------------- balanced transactions


def test_balanced_transaction_commits(owner_conn: Conn) -> None:
    a, b, c = (create_account(owner_conn) for _ in range(3))
    post_transaction(owner_conn, [(a, -300), (b, 100), (c, 200)])
    owner_conn.commit()
    assert count(owner_conn, "entries") == 3


def test_unbalanced_transaction_fails_at_commit_not_at_insert(owner_conn: Conn) -> None:
    a, b = create_account(owner_conn), create_account(owner_conn)
    owner_conn.commit()

    # Both inserts succeed: the check is deferred, so a transaction may be unbalanced
    # while its entries are being written...
    post_transaction(owner_conn, [(a, -100), (b, 99)])
    # ...but not when it commits.
    with pytest.raises(errors.CheckViolation, match="unbalanced: entries sum to -1"):
        owner_conn.commit()

    assert count(owner_conn, "transactions") == 0
    assert count(owner_conn, "entries") == 0


def test_balance_is_checked_per_transaction(owner_conn: Conn) -> None:
    # Two unbalanced transactions that cancel out overall still fail.
    a, b = create_account(owner_conn), create_account(owner_conn)
    post_transaction(owner_conn, [(a, -100), (b, 50)])
    post_transaction(owner_conn, [(a, -50), (b, 100)])
    with pytest.raises(errors.CheckViolation, match="unbalanced"):
        owner_conn.commit()


def test_transaction_without_entries_fails_at_commit(owner_conn: Conn) -> None:
    insert_transaction(owner_conn)
    with pytest.raises(errors.CheckViolation, match="fewer than two entries"):
        owner_conn.commit()


def test_entry_amount_cannot_be_zero(owner_conn: Conn) -> None:
    a = create_account(owner_conn)
    tx_id = insert_transaction(owner_conn)
    with pytest.raises(errors.CheckViolation, match="entries_amount_cents_check"):
        insert_entry(owner_conn, tx_id, a, 0)


# ---------------------------------------------------------------- overdraft


def test_non_overdraft_account_cannot_go_negative(owner_conn: Conn) -> None:
    a = create_account(owner_conn, allow_overdraft=False)
    with pytest.raises(errors.CheckViolation, match="accounts_no_overdraft"):
        owner_conn.execute("UPDATE accounts SET balance_cents = -1 WHERE id = %s", (a,))


def test_overdraft_account_can_go_negative(owner_conn: Conn) -> None:
    a = create_account(owner_conn, allow_overdraft=True)
    owner_conn.execute("UPDATE accounts SET balance_cents = -1 WHERE id = %s", (a,))
    owner_conn.commit()


# ---------------------------------------------------------------- reversals


def test_a_transaction_can_be_reversed_only_once(owner_conn: Conn) -> None:
    original = insert_transaction(owner_conn)
    insert_transaction(owner_conn, kind="reversal", reverses_id=original)
    with pytest.raises(errors.UniqueViolation, match="transactions_reverses_id_key"):
        insert_transaction(owner_conn, kind="reversal", reverses_id=original)


def test_only_a_reversal_has_reverses_id(owner_conn: Conn) -> None:
    original = insert_transaction(owner_conn)
    with pytest.raises(errors.CheckViolation, match="transactions_reversal_has_target"):
        insert_transaction(owner_conn, kind="transfer", reverses_id=original)


# ---------------------------------------------------------------- column checks


@pytest.mark.parametrize(
    ("statement", "violation"),
    [
        (
            "INSERT INTO accounts (name, currency) VALUES ('a', 'usd')",
            "accounts_currency_check",
        ),
        (
            "INSERT INTO accounts (name, currency) VALUES ('', 'USD')",
            "accounts_name_check",
        ),
        (
            "INSERT INTO accounts (name, currency, allow_overdraft, is_system)"
            " VALUES ('a', 'EUR', false, true)",
            "accounts_system_may_overdraft",
        ),
        (
            "INSERT INTO transactions (kind) VALUES ('refund')",
            "transactions_kind_check",
        ),
        (
            "INSERT INTO transactions (kind) VALUES ('reversal')",
            "transactions_reversal_has_target",
        ),
        (
            "INSERT INTO idempotency_keys (key, request_hash, response_status, response_body)"
            " VALUES ('', repeat('a', 64), 201, '{}')",
            "idempotency_keys_key_check",
        ),
        (
            "INSERT INTO idempotency_keys (key, request_hash, response_status, response_body)"
            " VALUES (repeat('k', 256), repeat('a', 64), 201, '{}')",
            "idempotency_keys_key_check",
        ),
        (
            "INSERT INTO idempotency_keys (key, request_hash, response_status, response_body)"
            " VALUES ('k', 'not-a-sha256', 201, '{}')",
            "idempotency_keys_request_hash_check",
        ),
        (
            # Only successful outcomes are stored; failures must be retryable.
            "INSERT INTO idempotency_keys (key, request_hash, response_status, response_body)"
            " VALUES ('k', repeat('a', 64), 422, '{}')",
            "idempotency_keys_response_status_check",
        ),
    ],
)
def test_check_constraints(owner_conn: Conn, statement: LiteralString, violation: str) -> None:
    with pytest.raises(errors.CheckViolation, match=violation):
        owner_conn.execute(statement)


def test_only_one_system_account_per_currency(owner_conn: Conn) -> None:
    with pytest.raises(errors.UniqueViolation, match="accounts_one_system_account_per_currency"):
        owner_conn.execute(
            "INSERT INTO accounts (name, currency, allow_overdraft, is_system)"
            " VALUES ('second funding', 'USD', true, true)"
        )
