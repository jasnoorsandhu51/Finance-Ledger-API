"""Database.transaction(): what the API wraps every unit of work in."""

import pytest
from sqlalchemy import Connection, func, select, text
from sqlalchemy.exc import OperationalError

from ledger.db import Database
from ledger.tables import accounts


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
