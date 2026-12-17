"""lock_accounts() takes row locks in ascending id order, whatever order it is given."""

import threading
import time

import psycopg
import pytest
from psycopg import errors
from sqlalchemy.dialects import postgresql

from ledger.db import Database
from ledger.services.locking import lock_accounts, lock_statement
from tests.pg import PgServer, create_account


def _wait_for_blocked_lock(conn: psycopg.Connection[tuple[int]], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = conn.execute("SELECT count(*) FROM pg_locks WHERE NOT granted").fetchone()
        if row and row[0] > 0:
            return
        time.sleep(0.02)
    pytest.fail("lock_accounts never blocked")


def test_locks_lower_id_first_even_when_given_last(clean_db: PgServer, db: Database) -> None:
    owner = clean_db.conninfo("ledger_owner")
    with psycopg.connect(owner, autocommit=True) as setup:
        low, high = create_account(setup), create_account(setup)
    assert low < high

    with (
        psycopg.connect(owner) as holder,
        psycopg.connect(owner, autocommit=True) as observer,
        psycopg.connect(owner) as probe,
    ):
        # Someone else holds the higher id.
        holder.execute("SELECT 1 FROM accounts WHERE id = %s FOR UPDATE", (high,))

        result: dict[str, object] = {}

        def lock_high_then_low() -> None:
            try:
                with db.transaction() as conn:
                    result["locked"] = sorted(lock_accounts(conn, [high, low]))
            except Exception as exc:  # pragma: no cover - surfaced by the assert below
                result["error"] = exc

        worker = threading.Thread(target=lock_high_then_low)
        worker.start()
        _wait_for_blocked_lock(observer)

        # The worker is stuck waiting for `high`, yet it already holds `low`:
        # it locked in ascending order, not in the order it was asked.
        with pytest.raises(errors.LockNotAvailable):
            probe.execute("SELECT 1 FROM accounts WHERE id = %s FOR UPDATE NOWAIT", (low,))
        probe.rollback()

        holder.rollback()  # release `high`; the worker can finish
        worker.join(timeout=5)

    assert not worker.is_alive()
    assert result == {"locked": [low, high]}


def test_returns_only_accounts_that_exist(clean_db: PgServer, db: Database) -> None:
    with psycopg.connect(clean_db.conninfo("ledger_owner"), autocommit=True) as setup:
        a = create_account(setup)

    with db.transaction() as conn:
        locked = lock_accounts(conn, [a, 999_999, a])

    assert list(locked) == [a]
    assert locked[a].id == a


def test_lock_order_is_guaranteed_by_the_query_not_by_the_plan() -> None:
    """Without ORDER BY the test above still passes today: a primary-key index scan
    happens to return ascending ids. Only ORDER BY makes that a guarantee, so pin it."""
    sql = str(lock_statement([5, 2]).compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "ORDER BY accounts.id" in sql
    assert sql.rstrip().endswith("FOR UPDATE")
