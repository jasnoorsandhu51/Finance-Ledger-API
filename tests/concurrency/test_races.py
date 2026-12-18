"""Many copies of one request at the same instant: exactly one takes effect."""

import httpx2 as httpx
import pytest

from ledger.db import Database
from ledger.errors import PROBLEM_TYPE_BASE
from ledger.services import reconciliation
from tests.concurrency.conftest import LiveServer
from tests.concurrency.load import Call, fire
from tests.http import create_account, fund, transfer
from tests.pg import Conn, count

pytestmark = pytest.mark.slow

COPIES = 20


@pytest.fixture
def pair(live_server: LiveServer) -> tuple[int, int]:
    with httpx.Client(base_url=live_server.base_url, timeout=30) as client:
        alice = int(create_account(client, name="Alice")["id"])
        bob = int(create_account(client, name="Bob")["id"])
        fund(client, alice, 10_000)
    return alice, bob


def test_one_key_sent_20_times_at_once_moves_money_once(
    live_server: LiveServer, owner_conn: Conn, db: Database, pair: tuple[int, int]
) -> None:
    alice, bob = pair
    before = count(owner_conn, "transactions")
    call = Call(
        "POST",
        "/transfers",
        json={"from_account_id": alice, "to_account_id": bob, "amount_cents": 2_500},
        headers={"Idempotency-Key": "same-key"},
    )

    run = fire(live_server.base_url, [call] * COPIES, concurrency=COPIES)

    # Each copy either did the work, replayed it, or found it in flight (409).
    assert set(run.statuses()) <= {201, 409}, run.statuses()
    created = [o for o in run.outcomes if o.status == 201]
    originals = [o for o in created if "idempotent-replayed" not in o.headers]
    assert len(originals) == 1
    assert {o.body["id"] for o in created} == {originals[0].body["id"]}
    in_flight = [o for o in run.outcomes if o.status == 409]
    assert all(o.body["type"] == PROBLEM_TYPE_BASE + "idempotency-key-in-use" for o in in_flight)

    assert count(owner_conn, "transactions") == before + 1
    owner_conn.rollback()
    keys = owner_conn.execute("SELECT count(*) FROM idempotency_keys WHERE key = 'same-key'")
    assert keys.fetchone() == (1,)
    assert reconciliation.run(db).ok


def test_20_reversals_of_one_transfer_with_different_keys(
    live_server: LiveServer, owner_conn: Conn, db: Database, pair: tuple[int, int]
) -> None:
    """Different keys, so idempotency doesn't help: the account locks and the
    already-reversed check (with UNIQUE (reverses_id) behind it) must."""
    alice, bob = pair
    with httpx.Client(base_url=live_server.base_url, timeout=30) as client:
        tx = transfer(client, alice, bob, 2_500).json()
        fund(client, bob, 50_000)  # so funds are never the reason a reversal fails
    calls = [
        Call("POST", f"/transactions/{tx['id']}/reversals", headers={"Idempotency-Key": f"r{i}"})
        for i in range(COPIES)
    ]

    run = fire(live_server.base_url, calls, concurrency=COPIES)

    assert run.statuses() == {201: 1, 409: COPIES - 1}
    assert all(
        o.body["type"] == PROBLEM_TYPE_BASE + "transaction-already-reversed"
        for o in run.outcomes
        if o.status == 409
    )
    owner_conn.rollback()
    row = owner_conn.execute(
        "SELECT count(*) FROM transactions WHERE reverses_id = %s", (tx["id"],)
    ).fetchone()
    assert row == (1,)
    assert reconciliation.run(db).ok
