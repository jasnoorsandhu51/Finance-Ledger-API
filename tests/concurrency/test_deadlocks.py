"""Opposite-direction transfers can't deadlock, and the suite would notice if they could."""

import threading
from collections.abc import Callable

import httpx2 as httpx
import psycopg
import pytest
from psycopg import errors

from ledger.db import Database
from ledger.services import reconciliation
from tests.concurrency.conftest import LiveServer
from tests.concurrency.load import Call, fire
from tests.http import create_account, fund
from tests.pg import Conn, PgServer
from tests.pg import create_account as insert_account

pytestmark = pytest.mark.slow

ROUNDS = 300  # transfers in each direction


def test_opposite_directions_never_deadlock(
    live_server: LiveServer, owner_conn: Conn, db: Database
) -> None:
    """A->B and B->A, interleaved, as fast as 50 clients can send them.

    Every transfer needs both rows, so this is the worst case for contention: each
    pair of opposite transfers is a deadlock waiting to happen if locks were taken
    in (from, to) order.
    """
    with httpx.Client(base_url=live_server.base_url, timeout=30) as client:
        a = int(create_account(client, name="A")["id"])
        b = int(create_account(client, name="B")["id"])
        fund(client, a, 100_000)
        fund(client, b, 100_000)
    log_offset = live_server.log_offset()

    def move(src: int, dst: int) -> Call:
        return Call(
            "POST",
            "/transfers",
            json={"from_account_id": src, "to_account_id": dst, "amount_cents": 1},
            headers={"Idempotency-Key": f"{src}-{dst}-{len(calls)}"},
        )

    calls: list[Call] = []
    for _ in range(ROUNDS):
        calls.append(move(a, b))
        calls.append(move(b, a))

    run = fire(live_server.base_url, calls, concurrency=50)

    assert run.statuses() == {201: 2 * ROUNDS}
    assert live_server.errors_since(log_offset) == []
    owner_conn.rollback()
    rows = owner_conn.execute(
        "SELECT balance_cents FROM accounts WHERE id IN (%s, %s)", (a, b)
    ).fetchall()
    assert rows == [(100_000,), (100_000,)]
    assert reconciliation.run(db).ok


# ---------------------------------------------------------------- negative control


def _lock_both(
    conninfo: str, first: int, second: int, barrier: threading.Barrier
) -> Callable[[], None]:
    def run() -> None:
        with psycopg.connect(conninfo) as conn:
            # Long lock_timeout: the deadlock detector (deadlock_timeout = 1 s) must fire first.
            conn.execute("SET lock_timeout = '10s'")
            conn.execute("SELECT 1 FROM accounts WHERE id = %s FOR UPDATE", (first,))
            barrier.wait()  # both now hold one row
            conn.execute("SELECT 1 FROM accounts WHERE id = %s FOR UPDATE", (second,))
            conn.rollback()

    return run


def test_locking_in_request_order_does_deadlock(clean_db: PgServer) -> None:
    """Proves the tests above could fail: lock in (from, to) order and Postgres deadlocks.

    Two transactions as ledger_app, each holding one account and asking for the
    other. Postgres detects the cycle and aborts one of them with DeadlockDetected,
    which the API would have turned into a 500.
    """
    with psycopg.connect(clean_db.conninfo("ledger_owner"), autocommit=True) as setup:
        a, b = insert_account(setup), insert_account(setup)

    app = clean_db.conninfo("ledger_app")
    barrier = threading.Barrier(2, timeout=10)
    raised: list[Exception] = []

    def guarded(fn: Callable[[], None]) -> Callable[[], None]:
        def run() -> None:
            try:
                fn()
            except Exception as exc:  # collected and asserted below
                raised.append(exc)

        return run

    threads = [
        threading.Thread(target=guarded(_lock_both(app, a, b, barrier))),  # A then B
        threading.Thread(target=guarded(_lock_both(app, b, a, barrier))),  # B then A
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    assert not any(t.is_alive() for t in threads)
    assert len(raised) == 1, raised  # one victim; the other then gets its lock
    assert isinstance(raised[0], errors.DeadlockDetected)
