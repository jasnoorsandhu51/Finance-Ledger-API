"""POST /transfers is exactly-once per Idempotency-Key."""

import json
import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ledger.services import idempotency
from tests.http import assert_problem, balance, create_account, fund, transfer
from tests.pg import Conn, count, snapshot


@pytest.fixture
def alice(client: TestClient) -> int:
    account_id = int(create_account(client, name="Alice")["id"])
    fund(client, account_id, 10_000)
    return account_id


@pytest.fixture
def bob(client: TestClient) -> int:
    return int(create_account(client, name="Bob")["id"])


# ---------------------------------------------------------------- the header


def test_missing_key_is_400_and_changes_nothing(
    client: TestClient, owner_conn: Conn, alice: int, bob: int
) -> None:
    before = snapshot(owner_conn)
    resp = client.post(
        "/transfers", json={"from_account_id": alice, "to_account_id": bob, "amount_cents": 1}
    )
    assert_problem(resp, 400, "idempotency-key-required")
    assert snapshot(owner_conn) == before


@pytest.mark.parametrize(
    "key",
    [
        pytest.param("", id="empty"),
        pytest.param("k" * 256, id="too-long"),
        pytest.param("has space", id="space"),
        pytest.param("tab\tinside", id="control-char"),
    ],
)
def test_invalid_key_is_400(client: TestClient, alice: int, bob: int, key: str) -> None:
    assert_problem(transfer(client, alice, bob, 1, key=key), 400, "idempotency-key-invalid")


@pytest.mark.parametrize("key", ["k", "k" * 255, "order-2026-12-16/#42~retry"])
def test_valid_keys(client: TestClient, alice: int, bob: int, key: str) -> None:
    assert transfer(client, alice, bob, 1, key=key).status_code == 201


# ---------------------------------------------------------------- replay


def test_five_retries_move_money_once(
    client: TestClient, owner_conn: Conn, alice: int, bob: int
) -> None:
    before = snapshot(owner_conn)

    responses = [transfer(client, alice, bob, 2_500, key="pay-rent-dec") for _ in range(5)]

    assert [r.status_code for r in responses] == [201] * 5
    assert len({r.json()["id"] for r in responses}) == 1
    after = snapshot(owner_conn)
    assert after["transactions"] == before["transactions"] + 1
    assert after["entries"] == before["entries"] + 2
    assert after["idempotency_keys"] == before["idempotency_keys"] + 1
    assert balance(client, alice) == 7_500
    assert balance(client, bob) == 2_500


def test_replay_is_byte_identical_and_marked(client: TestClient, alice: int, bob: int) -> None:
    first = transfer(client, alice, bob, 2_500, key="k1", description="café ☕")
    replay = transfer(client, alice, bob, 2_500, key="k1", description="café ☕")

    assert replay.status_code == first.status_code == 201
    assert replay.content == first.content
    assert replay.headers["location"] == first.headers["location"]
    assert replay.headers["idempotent-replayed"] == "true"
    assert "idempotent-replayed" not in first.headers


def test_replay_matches_the_stored_transaction(client: TestClient, alice: int, bob: int) -> None:
    created = transfer(client, alice, bob, 2_500, key="k1").json()
    assert client.get(f"/transactions/{created['id']}").json() == created


def test_same_body_in_another_form_is_a_replay(client: TestClient, alice: int, bob: int) -> None:
    """Key order, whitespace and an explicit default don't make it a different request."""
    first = transfer(client, alice, bob, 2_500, key="k1")
    raw = (
        f'{{ "amount_cents": 2500, "description": null,'
        f'   "to_account_id": {bob}, "from_account_id": {alice} }}'
    )
    retry = client.post(
        "/transfers",
        content=raw,
        headers={"Idempotency-Key": "k1", "content-type": "application/json"},
    )
    assert retry.status_code == 201
    assert retry.headers["idempotent-replayed"] == "true"
    assert retry.content == first.content


def test_replay_survives_a_later_change_in_balance(
    client: TestClient, alice: int, bob: int
) -> None:
    """A replay returns the saved outcome; it does not re-check funds."""
    first = transfer(client, alice, bob, 10_000, key="all-in")
    assert balance(client, alice) == 0

    retry = transfer(client, alice, bob, 10_000, key="all-in")

    assert retry.status_code == 201
    assert retry.content == first.content
    assert balance(client, alice) == 0


def test_key_row_is_written_with_the_transfer(
    client: TestClient, owner_conn: Conn, alice: int, bob: int
) -> None:
    resp = transfer(client, alice, bob, 2_500, key="k1")
    owner_conn.rollback()
    row = owner_conn.execute(
        "SELECT response_status, response_body, transaction_id::text"
        " FROM idempotency_keys WHERE key = 'k1'"
    ).fetchone()
    assert row == (201, resp.json(), resp.json()["id"])


# ---------------------------------------------------------------- mismatch: 422


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"amount": 2_501}, id="amount"),
        pytest.param({"description": "other"}, id="description"),
        pytest.param({"swap": True}, id="direction"),
    ],
)
def test_reusing_a_key_for_a_different_request_is_422(
    client: TestClient, owner_conn: Conn, alice: int, bob: int, change: dict[str, Any]
) -> None:
    assert transfer(client, alice, bob, 2_500, key="k1").status_code == 201
    before = snapshot(owner_conn)

    src, dst = (bob, alice) if change.get("swap") else (alice, bob)
    extra = {"description": change["description"]} if "description" in change else {}
    resp = transfer(client, src, dst, change.get("amount", 2_500), key="k1", **extra)

    assert_problem(resp, 422, "idempotency-key-reused")
    assert snapshot(owner_conn) == before


# ---------------------------------------------------------------- failures don't burn the key


def test_failed_transfer_does_not_burn_the_key(
    client: TestClient, owner_conn: Conn, alice: int, bob: int
) -> None:
    before = snapshot(owner_conn)
    assert_problem(transfer(client, alice, bob, 50_000, key="big"), 422, "insufficient-funds")
    assert snapshot(owner_conn) == before  # no key row either

    fund(client, alice, 40_000)
    retry = transfer(client, alice, bob, 50_000, key="big")

    assert retry.status_code == 201
    assert "idempotent-replayed" not in retry.headers
    assert balance(client, bob) == 50_000


def test_crash_before_the_key_is_saved_leaves_nothing(
    client: TestClient,
    owner_conn: Conn,
    alice: int,
    bob: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entries and key row are one transaction: no 'money moved but key missing' state."""
    real_save = idempotency.save

    def crash(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("simulated crash between ledger write and key insert")

    monkeypatch.setattr(idempotency, "save", crash)
    before = snapshot(owner_conn)

    assert_problem(transfer(client, alice, bob, 2_500, key="k1"), 500, None)
    assert snapshot(owner_conn) == before  # the transfer rolled back with it

    monkeypatch.setattr(idempotency, "save", real_save)
    assert transfer(client, alice, bob, 2_500, key="k1").status_code == 201
    assert balance(client, bob) == 2_500  # moved exactly once


# ---------------------------------------------------------------- in flight: 409


def test_key_in_flight_is_409(client: TestClient, owner_conn: Conn, alice: int, bob: int) -> None:
    """Another transaction holds the key's advisory lock: we answer 409 at once."""
    owner_conn.rollback()
    owner_conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('k1', 0))")
    before_counts = (count(owner_conn, "transactions"), count(owner_conn, "idempotency_keys"))

    assert_problem(transfer(client, alice, bob, 2_500, key="k1"), 409, "idempotency-key-in-use")

    assert (count(owner_conn, "transactions"), count(owner_conn, "idempotency_keys")) == (
        before_counts
    )
    owner_conn.rollback()  # the "other request" finishes and releases the key
    assert transfer(client, alice, bob, 2_500, key="k1").status_code == 201


def test_unique_key_is_the_backstop_when_the_lookup_misses(
    client: TestClient,
    owner_conn: Conn,
    alice: int,
    bob: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If two requests ever both got past steps 1-2, the PK stops the second write."""
    assert transfer(client, alice, bob, 2_500, key="k1").status_code == 201
    monkeypatch.setattr(idempotency, "find", lambda *args: None)  # pretend we saw nothing
    before = snapshot(owner_conn)

    assert_problem(transfer(client, alice, bob, 2_500, key="k1"), 409, "idempotency-key-in-use")

    assert snapshot(owner_conn) == before  # the duplicate transfer rolled back
    assert balance(client, bob) == 2_500


# ---------------------------------------------------------------- docs & logs


def test_openapi_documents_the_header(client: TestClient) -> None:
    op = client.get("/openapi.json").json()["paths"]["/transfers"]["post"]
    [param] = [p for p in op["parameters"] if p["name"] == "Idempotency-Key"]
    assert param["in"] == "header"
    assert "Required" in param["description"]
    assert {"400", "409", "422"} <= set(op["responses"])


def test_logs_the_idempotency_outcome_of_every_attempt(
    client: TestClient, owner_conn: Conn, alice: int, bob: int, caplog: pytest.LogCaptureFixture
) -> None:
    transfer(client, alice, bob, 2_500, key="k1")  # new, committed
    transfer(client, alice, bob, 2_500, key="k1")  # replayed
    transfer(client, alice, bob, 9_999, key="k1")  # same key, different body
    owner_conn.rollback()
    owner_conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('k2', 0))")
    transfer(client, alice, bob, 2_500, key="k2")  # in flight elsewhere
    owner_conn.rollback()
    transfer(client, alice, bob, 10**9, key="k3")  # new, but insufficient funds

    formatter = logging.getLogger().handlers[0].formatter
    assert formatter is not None
    events = [
        json.loads(formatter.format(r)) for r in caplog.records if r.name == "ledger.transfers"
    ]
    assert [(e["event"], e["idempotency"], e.get("reason")) for e in events] == [
        ("transfer.committed", "new", None),
        ("transfer.replayed", "replayed", None),
        ("transfer.rejected", "mismatch", "idempotency-key-reused"),
        ("transfer.rejected", "conflict", "idempotency-key-in-use"),
        ("transfer.rejected", "new", "insufficient-funds"),
    ]
    assert [e["idempotency_key"] for e in events] == ["k1", "k1", "k1", "k2", "k3"]
    assert events[0]["transaction_id"] == events[1]["transaction_id"]
