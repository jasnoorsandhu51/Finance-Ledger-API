"""POST /transactions/{id}/reversals."""

import json
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from ledger.db import Database
from ledger.errors import TransactionAlreadyReversedError
from ledger.schemas import ReversalCreate, Transaction
from ledger.services import reversals
from tests.http import (
    assert_problem,
    balance,
    create_account,
    fund,
    key_header,
    reverse,
    transfer,
)
from tests.pg import Conn, ledger_total, snapshot


@pytest.fixture
def alice(client: TestClient) -> int:
    """A funded USD account (10_000 cents) that may not overdraw."""
    account_id = int(create_account(client, name="Alice")["id"])
    fund(client, account_id, 10_000)
    return account_id


@pytest.fixture
def bob(client: TestClient) -> int:
    return int(create_account(client, name="Bob")["id"])


@pytest.fixture
def rent(client: TestClient, alice: int, bob: int) -> dict[str, Any]:
    """A committed transfer of 2_500 from Alice to Bob."""
    resp = transfer(client, alice, bob, 2_500, description="rent")
    assert resp.status_code == 201
    data: dict[str, Any] = resp.json()
    return data


# ---------------------------------------------------------------- happy path


def test_reversal_restores_both_balances_exactly(
    client: TestClient, alice: int, bob: int, rent: dict[str, Any]
) -> None:
    assert (balance(client, alice), balance(client, bob)) == (7_500, 2_500)

    resp = reverse(client, rent["id"])

    assert resp.status_code == 201, resp.text
    assert (balance(client, alice), balance(client, bob)) == (10_000, 0)


def test_reversal_negates_every_entry(
    client: TestClient, alice: int, bob: int, rent: dict[str, Any]
) -> None:
    resp = reverse(client, rent["id"], description="charged twice")

    tx = resp.json()
    assert resp.headers["location"] == f"/transactions/{tx['id']}"
    assert tx["id"] != rent["id"]
    assert tx["kind"] == "reversal"
    assert tx["reverses_id"] == rent["id"]
    assert tx["description"] == "charged twice"
    assert [(e["account_id"], e["amount_cents"]) for e in tx["entries"]] == [
        (alice, 2_500),
        (bob, -2_500),
    ]
    assert client.get(f"/transactions/{tx['id']}").json() == tx


def test_body_is_optional(client: TestClient, rent: dict[str, Any]) -> None:
    resp = client.post(f"/transactions/{rent['id']}/reversals", headers=key_header())
    assert resp.status_code == 201, resp.text
    assert resp.json()["description"] is None


def test_reversal_writes_one_transaction_and_its_entries(
    client: TestClient, owner_conn: Conn, rent: dict[str, Any]
) -> None:
    before = snapshot(owner_conn)
    reverse(client, rent["id"])
    after = snapshot(owner_conn)

    assert after["transactions"] == before["transactions"] + 1
    assert after["entries"] == before["entries"] + 2
    assert after["idempotency_keys"] == before["idempotency_keys"] + 1
    assert ledger_total(owner_conn) == 0


def test_reversal_shows_in_both_histories(
    client: TestClient, alice: int, bob: int, rent: dict[str, Any]
) -> None:
    tx = reverse(client, rent["id"]).json()
    for account_id, amount, after in ((alice, 2_500, 10_000), (bob, -2_500, 0)):
        newest = client.get(f"/accounts/{account_id}/entries").json()["items"][0]
        assert (newest["transaction_id"], newest["amount_cents"]) == (tx["id"], amount)
        assert newest["balance_after_cents"] == after


def test_overdraft_account_may_go_negative(client: TestClient, alice: int) -> None:
    carol = int(create_account(client, name="Carol", allow_overdraft=True)["id"])
    dave = int(create_account(client, name="Dave")["id"])
    paid = transfer(client, alice, carol, 2_500).json()
    transfer(client, carol, dave, 2_500)  # Carol spends it

    assert reverse(client, paid["id"]).status_code == 201
    assert balance(client, carol) == -2_500


# ---------------------------------------------------------------- rejections


def test_second_reversal_is_409_and_changes_nothing(
    client: TestClient, owner_conn: Conn, rent: dict[str, Any]
) -> None:
    assert reverse(client, rent["id"]).status_code == 201
    before = snapshot(owner_conn)

    problem = assert_problem(reverse(client, rent["id"]), 409, "transaction-already-reversed")

    assert rent["id"] in problem["detail"]
    assert snapshot(owner_conn) == before


def test_a_reversal_cannot_be_reversed(
    client: TestClient, owner_conn: Conn, rent: dict[str, Any]
) -> None:
    reversal = reverse(client, rent["id"]).json()
    before = snapshot(owner_conn)

    assert_problem(reverse(client, reversal["id"]), 422, "reversal-not-reversible")
    assert snapshot(owner_conn) == before


def test_reversal_that_would_overdraw_is_422_and_does_not_burn_the_key(
    client: TestClient, owner_conn: Conn, alice: int, bob: int, rent: dict[str, Any]
) -> None:
    carol = int(create_account(client, name="Carol")["id"])
    transfer(client, bob, carol, 2_500)  # Bob spends the rent: reversing it would overdraw
    before = snapshot(owner_conn)

    problem = assert_problem(reverse(client, rent["id"], key="undo"), 422, "insufficient-funds")

    assert problem["detail"] == f"Account {bob} does not have enough funds for this reversal."
    assert snapshot(owner_conn) == before
    fund(client, bob, 2_500)
    assert reverse(client, rent["id"], key="undo").status_code == 201
    assert (balance(client, alice), balance(client, bob)) == (10_000, 0)


def test_unknown_transaction_is_404(client: TestClient, owner_conn: Conn) -> None:
    before = snapshot(owner_conn)
    assert_problem(reverse(client, str(uuid.uuid4())), 404, "transaction-not-found")
    assert snapshot(owner_conn) == before


def test_malformed_transaction_id_is_422(client: TestClient) -> None:
    assert_problem(reverse(client, "not-a-uuid"), 422, "validation-error")


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"amount_cents": 1}, id="unknown-field"),
        pytest.param({"description": 5}, id="description-not-a-string"),
        pytest.param({"description": "x" * 501}, id="description-too-long"),
    ],
)
def test_invalid_body_is_422(client: TestClient, rent: dict[str, Any], body: Any) -> None:
    resp = client.post(f"/transactions/{rent['id']}/reversals", json=body, headers=key_header())
    assert_problem(resp, 422, "validation-error")


def test_missing_key_is_400(client: TestClient, owner_conn: Conn, rent: dict[str, Any]) -> None:
    before = snapshot(owner_conn)
    resp = client.post(f"/transactions/{rent['id']}/reversals")
    assert_problem(resp, 400, "idempotency-key-required")
    assert snapshot(owner_conn) == before


# ---------------------------------------------------------------- idempotency


def test_retry_with_the_same_key_replays(
    client: TestClient, owner_conn: Conn, alice: int, rent: dict[str, Any]
) -> None:
    first = reverse(client, rent["id"], key="undo-rent")
    before = snapshot(owner_conn)

    retry = reverse(client, rent["id"], key="undo-rent")

    assert retry.status_code == 201
    assert retry.content == first.content
    assert retry.headers["idempotent-replayed"] == "true"
    assert snapshot(owner_conn) == before
    assert balance(client, alice) == 10_000


@pytest.mark.parametrize(
    ("first", "retry"),
    [
        pytest.param(None, {}, id="no-body-then-empty"),
        pytest.param({"description": None}, None, id="explicit-null-then-no-body"),
    ],
)
def test_no_body_and_defaults_are_the_same_request(
    client: TestClient, rent: dict[str, Any], first: Any, retry: Any
) -> None:
    url = f"/transactions/{rent['id']}/reversals"
    a = client.post(url, json=first, headers=key_header("k1"))
    b = client.post(url, json=retry, headers=key_header("k1"))
    assert (a.status_code, b.status_code) == (201, 201)
    assert b.headers["idempotent-replayed"] == "true"


def test_upper_case_id_is_the_same_request(client: TestClient, rent: dict[str, Any]) -> None:
    assert reverse(client, rent["id"], key="k1").status_code == 201
    retry = reverse(client, rent["id"].upper(), key="k1")
    assert retry.status_code == 201
    assert retry.headers["idempotent-replayed"] == "true"


def test_same_key_for_another_transaction_is_422(
    client: TestClient, owner_conn: Conn, alice: int, bob: int, rent: dict[str, Any]
) -> None:
    other = transfer(client, alice, bob, 1).json()
    assert reverse(client, rent["id"], key="k1").status_code == 201
    before = snapshot(owner_conn)

    assert_problem(reverse(client, other["id"], key="k1"), 422, "idempotency-key-reused")
    assert snapshot(owner_conn) == before


def test_transfer_key_cannot_be_replayed_as_a_reversal(
    client: TestClient, alice: int, bob: int
) -> None:
    tx = transfer(client, alice, bob, 1, key="k1").json()
    assert_problem(reverse(client, tx["id"], key="k1"), 422, "idempotency-key-reused")


# ---------------------------------------------------------------- races


def test_unique_reverses_id_is_the_backstop(
    client: TestClient,
    owner_conn: Conn,
    bob: int,
    rent: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the already-reversed check ever missed, UNIQUE (reverses_id) still says no."""
    assert reverse(client, rent["id"]).status_code == 201
    fund(client, bob, 2_500)  # so the funds check can't be what stops the duplicate
    monkeypatch.setattr(reversals, "is_reversed", lambda *args: False)
    before = snapshot(owner_conn)

    assert_problem(reverse(client, rent["id"]), 409, "transaction-already-reversed")
    assert snapshot(owner_conn) == before


def test_concurrent_reversal_waits_for_the_lock_then_sees_the_first(
    db: Database, owner_conn: Conn, rent: dict[str, Any]
) -> None:
    """Two reversals of one transaction (different keys): the second blocks, then 409."""
    tx_id = UUID(rent["id"])

    def second_reversal() -> Transaction:
        with db.transaction() as conn:
            return reversals.post_reversal(conn, tx_id, ReversalCreate())

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction() as conn:
            reversals.post_reversal(conn, tx_id, ReversalCreate())  # holds the account locks
            second = pool.submit(second_reversal)
            _wait_until_a_session_waits_for_a_lock(owner_conn)
        # First reversal committed here; the second now gets the locks and checks.
        with pytest.raises(TransactionAlreadyReversedError):
            second.result(timeout=10)

    owner_conn.rollback()
    row = owner_conn.execute(
        "SELECT count(*) FROM transactions WHERE reverses_id = %s", (tx_id,)
    ).fetchone()
    assert row == (1,)


def _wait_until_a_session_waits_for_a_lock(conn: Conn, timeout: float = 5.0) -> None:
    # pg_locks (unlike pg_stat_activity) shows other roles' sessions to everyone.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        conn.rollback()
        row = conn.execute("SELECT count(*) FROM pg_locks WHERE NOT granted").fetchone()
        if row and row[0] > 0:
            return
        time.sleep(0.01)
    pytest.fail("the second reversal never waited for a lock")


# ---------------------------------------------------------------- docs & logs


def test_openapi_documents_the_endpoint(client: TestClient) -> None:
    op = client.get("/openapi.json").json()["paths"]["/transactions/{transaction_id}/reversals"]
    post = op["post"]
    assert "Idempotency-Key" in {p["name"] for p in post["parameters"]}
    assert {"201", "400", "404", "409", "422"} <= set(post["responses"])


def _events(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    formatter = logging.getLogger().handlers[0].formatter
    assert formatter is not None
    return [json.loads(formatter.format(r)) for r in caplog.records if r.name == "ledger.reversals"]


def test_logs_each_outcome(
    client: TestClient, rent: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    created = reverse(client, rent["id"], key="k1").json()
    reverse(client, rent["id"], key="k1")
    reverse(client, rent["id"], key="k2")

    events = _events(caplog)
    assert [e["event"] for e in events] == [
        "reversal.committed",
        "reversal.replayed",
        "reversal.rejected",
    ]
    assert {e["reverses_id"] for e in events} == {rent["id"]}
    assert events[0]["transaction_id"] == created["id"]
    assert events[2]["reason"] == "transaction-already-reversed"
