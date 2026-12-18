"""Database.transaction(): what the API wraps every unit of work in.
Database.snapshot(): the consistent read-only view reconciliation runs in."""

import pytest
from sqlalchemy import Connection, func, select, text
from sqlalchemy.exc import InternalError, OperationalError

from ledger.db import Database
from ledger.errors import LockTimeoutError
from ledger.tables import accounts
from tests.pg import Conn, create_account


def _setting(conn: Connection, name: str) -> str:
    return str(conn.execute(text(f"SHOW {name}")).scalar_one())


def test_sets_timeouts_for_the_transaction_only(db: Database) -> None:
    with db.engine.connect() as conn:
        default_lock_timeout = _setting(conn, "lock_timeout")
    assert default_lock_timeout != "5s"

    with db.transaction() as conn:
        assert _setting(conn, "lock_timeout") == "5s"
        assert _setting(conn, "statement_timeout") == "10s"
        assert _setting(conn, "transaction_isolation") == "read committed"

    # SET LOCAL ends with the transaction, so a pooled connection comes back clean.
    # (A session-level SET would leak into whichever request reuses the connection.)
    with db.engine.connect() as conn:
        assert _setting(conn, "lock_timeout") == default_lock_timeout


def _account_count(db: Database) -> int:
    with db.transaction() as conn:
        return conn.execute(select(func.count()).select_from(accounts)).scalar_one()


def test_commits_when_the_block_succeeds(db: Database) -> None:
    before = _account_count(db)
    with db.transaction() as conn:
        conn.execute(accounts.insert().values(name="a", currency="USD", allow_overdraft=False))
    assert _account_count(db) == before + 1


def test_rolls_back_when_the_block_raises(db: Database) -> None:
    before = _account_count(db)

    def insert_then_fail() -> None:
        with db.transaction() as conn:
            conn.execute(accounts.insert().values(name="a", currency="USD", allow_overdraft=False))
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        insert_then_fail()
    assert _account_count(db) == before


def test_statement_timeout_cancels_slow_queries(db: Database) -> None:
    fast = Database(db.engine, lock_timeout_ms=5_000, statement_timeout_ms=50)
    with pytest.raises(OperationalError, match="statement timeout"), fast.transaction() as conn:
        conn.execute(text("SELECT pg_sleep(1)"))


def test_a_lock_wait_past_lock_timeout_becomes_lock_timeout_error(
    db: Database, app_conn: Conn
) -> None:
    account_id = create_account(app_conn)
    app_conn.commit()
    app_conn.execute("SELECT 1 FROM accounts WHERE id = %s FOR UPDATE", (account_id,))  # held

    impatient = Database(db.engine, lock_timeout_ms=50, statement_timeout_ms=5_000)
    with pytest.raises(LockTimeoutError), impatient.transaction() as conn:
        conn.execute(select(accounts.c.id).where(accounts.c.id == account_id).with_for_update())


# ---------------------------------------------------------------- snapshot


def test_snapshot_is_a_read_only_repeatable_read_transaction(db: Database) -> None:
    with db.snapshot() as conn:
        assert _setting(conn, "transaction_isolation") == "repeatable read"
        assert _setting(conn, "transaction_read_only") == "on"
        assert _setting(conn, "statement_timeout") == "0"
        with pytest.raises(InternalError, match="read-only transaction"):
            conn.execute(accounts.insert().values(name="a", currency="USD", allow_overdraft=False))

    # The isolation level is per checkout: the pooled connection is back to the default.
    with db.transaction() as conn:
        assert _setting(conn, "transaction_isolation") == "read committed"


def test_snapshot_does_not_see_commits_made_after_its_first_query(
    db: Database, app_conn: Conn
) -> None:
    """Why reconciliation uses it: two queries in one snapshot see the same data."""
    with db.snapshot() as conn:
        before = conn.execute(select(func.count()).select_from(accounts)).scalar_one()
        create_account(app_conn)
        app_conn.commit()  # committed, and READ COMMITTED would now see it
        again = conn.execute(select(func.count()).select_from(accounts)).scalar_one()
    assert again == before
    assert _account_count(db) == before + 1
