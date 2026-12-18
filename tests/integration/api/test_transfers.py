"""POST /transfers and GET /transactions/{id}."""

import json
import logging
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ledger.config import Settings
from ledger.main import create_app
from ledger.schemas import MAX_AMOUNT_CENTS, Account
from ledger.services import locking, posting
from ledger.services import transfers as transfers_service
from tests.http import (
    SYSTEM_ACCOUNT_ID,
    assert_problem,
    balance,
    create_account,
    fund,
    key_header,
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


# ---------------------------------------------------------------- happy path


def test_transfer_moves_money(client: TestClient, alice: int, bob: int) -> None:
    resp = transfer(client, alice, bob, 2_500, description="rent")

    assert resp.status_code == 201
    tx = resp.json()
    assert resp.headers["location"] == f"/transactions/{tx['id']}"
    assert tx["kind"] == "transfer"
    assert tx["reverses_id"] is None
    assert tx["description"] == "rent"
    assert [(e["account_id"], e["amount_cents"]) for e in tx["entries"]] == [
        (alice, -2_500),
        (bob, 2_500),
    ]
    assert balance(client, alice) == 7_500
    assert balance(client, bob) == 2_500


def test_transfer_writes_one_transaction_two_entries_two_balances(
    client: TestClient, owner_conn: Conn, alice: int, bob: int
) -> None:
    before = snapshot(owner_conn)

    tx = transfer(client, alice, bob, 2_500).json()

    after = snapshot(owner_conn)
    assert after["transactions"] == before["transactions"] + 1
    assert after["entries"] == before["entries"] + 2
    changed = {
        acc: after["balances"][acc] - before["balances"][acc]
        for acc in before["balances"]
        if after["balances"][acc] != before["balances"][acc]
    }
    assert changed == {alice: -2_500, bob: 2_500}

    rows = owner_conn.execute(
        "SELECT account_id, amount_cents FROM entries WHERE transaction_id = %s ORDER BY id",
        (tx["id"],),
    ).fetchall()
    assert rows == [(alice, -2_500), (bob, 2_500)]


def test_funding_comes_from_the_system_account(
    client: TestClient, owner_conn: Conn, bob: int
) -> None:
    fund(client, bob, 4_200)

    assert balance(client, bob) == 4_200
    assert balance(client, SYSTEM_ACCOUNT_ID) == -4_200
    assert ledger_total(owner_conn) == 0


def test_the_whole_balance_can_be_spent(client: TestClient, alice: int, bob: int) -> None:
    assert transfer(client, alice, bob, 10_000).status_code == 201
    assert balance(client, alice) == 0


def test_overdraft_account_can_go_negative(client: TestClient, bob: int) -> None:
    credit_line = int(create_account(client, name="Credit", allow_overdraft=True)["id"])

    assert transfer(client, credit_line, bob, 7_000).status_code == 201

    assert balance(client, credit_line) == -7_000
    assert balance(client, bob) == 7_000


def test_ledger_always_sums_to_zero(
    client: TestClient, owner_conn: Conn, alice: int, bob: int
) -> None:
    carol = int(create_account(client, name="Carol", allow_overdraft=True)["id"])
    moves = [(alice, bob, 3_000), (bob, carol, 1_000), (carol, alice, 9_999), (bob, alice, 2_000)]
    for src, dst, amount in moves:
        assert transfer(client, src, dst, amount).status_code == 201
        assert ledger_total(owner_conn) == 0

    # The cached balance of every account equals the sum of its entries.
    owner_conn.rollback()
    mismatches = owner_conn.execute("""
        SELECT a.id FROM accounts a
          LEFT JOIN entries e ON e.account_id = a.id
         GROUP BY a.id
        HAVING a.balance_cents <> COALESCE(SUM(e.amount_cents), 0)
    """).fetchall()
    assert mismatches == []


# ---------------------------------------------------------------- rejections


Ids = dict[str, int]


@pytest.mark.parametrize(
    ("make_body", "status", "slug"),
    [
        pytest.param(
            lambda i: (i["alice"], i["alice"], 100), 422, "same-account", id="same-account"
        ),
        pytest.param(
            lambda i: (i["alice"], i["euro"], 100), 422, "currency-mismatch", id="currency"
        ),
        pytest.param(
            lambda i: (i["alice"], i["bob"], 10_001), 422, "insufficient-funds", id="funds+1"
        ),
        pytest.param(
            lambda i: (i["bob"], i["alice"], 1), 422, "insufficient-funds", id="empty-account"
        ),
        pytest.param(
            lambda i: (999_999, i["bob"], 100), 404, "account-not-found", id="missing-source"
        ),
        pytest.param(
            lambda i: (i["alice"], 999_999, 100), 404, "account-not-found", id="missing-dest"
        ),
    ],
)
def test_rejected_transfer_changes_nothing(
    client: TestClient,
    owner_conn: Conn,
    alice: int,
    bob: int,
    make_body: Callable[[Ids], tuple[int, int, int]],
    status: int,
    slug: str,
) -> None:
    euro = int(create_account(client, name="Euro", currency="EUR")["id"])
    src, dst, amount = make_body({"alice": alice, "bob": bob, "euro": euro})
    before = snapshot(owner_conn)

    problem = assert_problem(transfer(client, src, dst, amount), status, slug)

    assert snapshot(owner_conn) == before
    if slug == "account-not-found":
        assert "999999" in problem["detail"]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"amount_cents": 0}, id="zero"),
        pytest.param({"amount_cents": -100}, id="negative"),
        pytest.param({"amount_cents": 12.5}, id="fractional"),
        pytest.param({"amount_cents": 100.0}, id="whole-float"),
        pytest.param({"amount_cents": "100"}, id="string"),
        pytest.param({"amount_cents": True}, id="bool"),
        pytest.param({"amount_cents": MAX_AMOUNT_CENTS + 1}, id="over-max"),
        pytest.param({"amount_cents": None}, id="null"),
        pytest.param({"from_account_id": "2"}, id="id-as-string"),
        pytest.param({"from_account_id": 0}, id="id-zero"),
        pytest.param({"to_account_id": 2**63}, id="id-over-bigint"),
        pytest.param({"description": "x" * 501}, id="description-too-long"),
        pytest.param({"currency": "USD"}, id="unknown-field"),
    ],
)
def test_invalid_transfer_body_is_422_and_changes_nothing(
    client: TestClient, owner_conn: Conn, alice: int, bob: int, body: dict[str, Any]
) -> None:
    valid = {"from_account_id": alice, "to_account_id": bob, "amount_cents": 100}
    before = snapshot(owner_conn)

    assert_problem(
        client.post("/transfers", json={**valid, **body}, headers=key_header()),
        422,
        "validation-error",
    )

    assert snapshot(owner_conn) == before


@pytest.mark.parametrize("missing", ["from_account_id", "to_account_id", "amount_cents"])
def test_required_fields(client: TestClient, alice: int, bob: int, missing: str) -> None:
    body = {"from_account_id": alice, "to_account_id": bob, "amount_cents": 100}
    del body[missing]
    problem = assert_problem(
        client.post("/transfers", json=body, headers=key_header()), 422, "validation-error"
    )
    assert problem["errors"][0]["loc"] == ["body", missing]


# ---------------------------------------------------------------- atomicity


def test_failure_after_partial_writes_rolls_everything_back(
    client: TestClient, owner_conn: Conn, alice: int, bob: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crash after the transaction, both entries and one balance update are written."""
    real = posting._apply_to_balance
    calls = 0

    def crash_on_second_call(*args: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("simulated crash mid-transfer")
        real(*args)

    monkeypatch.setattr(posting, "_apply_to_balance", crash_on_second_call)
    before = snapshot(owner_conn)

    assert_problem(transfer(client, alice, bob, 2_500), 500, None)

    assert calls == 2
    assert snapshot(owner_conn) == before


def test_database_rejects_an_overdraft_the_code_missed(
    client: TestClient, owner_conn: Conn, alice: int, bob: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defence in depth: break the code's funds check and Postgres still says no."""
    real = locking.lock_accounts

    def lie_about_overdraft(*args: Any) -> dict[int, Account]:
        return {k: v.model_copy(update={"allow_overdraft": True}) for k, v in real(*args).items()}

    monkeypatch.setattr(transfers_service, "lock_accounts", lie_about_overdraft)
    before = snapshot(owner_conn)

    # The code lets it through; CHECK (allow_overdraft OR balance_cents >= 0) does not.
    assert_problem(transfer(client, alice, bob, 50_000), 500, None)

    assert snapshot(owner_conn) == before


# ---------------------------------------------------------------- GET /transactions


def test_get_transaction_returns_what_the_transfer_returned(
    client: TestClient, alice: int, bob: int
) -> None:
    created = transfer(client, alice, bob, 1_234, description="lunch").json()

    resp = client.get(f"/transactions/{created['id']}")

    assert resp.status_code == 200
    assert resp.json() == created


def test_missing_transaction_is_404(client: TestClient) -> None:
    tx_id = uuid.uuid4()
    problem = assert_problem(client.get(f"/transactions/{tx_id}"), 404, "transaction-not-found")
    assert str(tx_id) in problem["detail"]


def test_malformed_transaction_id_is_422(client: TestClient) -> None:
    assert_problem(client.get("/transactions/not-a-uuid"), 422, "validation-error")


# ---------------------------------------------------------------- logging


def _events(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    formatter = logging.getLogger().handlers[0].formatter
    assert formatter is not None
    return [json.loads(formatter.format(r)) for r in caplog.records if r.name == "ledger.transfers"]


def test_logs_one_event_per_committed_transfer(
    client: TestClient, alice: int, bob: int, caplog: pytest.LogCaptureFixture
) -> None:
    tx = transfer(client, alice, bob, 2_500).json()

    [event] = _events(caplog)
    assert event["event"] == "transfer.committed"
    assert event["transaction_id"] == tx["id"]
    assert (event["from_account_id"], event["to_account_id"]) == (alice, bob)
    assert event["amount_cents"] == 2_500
    assert isinstance(event["duration_ms"], float)
    assert event["request_id"]


def test_logs_rejections_with_their_reason(
    client: TestClient, alice: int, bob: int, caplog: pytest.LogCaptureFixture
) -> None:
    transfer(client, alice, bob, 999_999)

    [event] = _events(caplog)
    assert event["event"] == "transfer.rejected"
    assert event["reason"] == "insufficient-funds"


def test_one_request_id_ties_a_transfers_log_lines_together(
    client: TestClient, alice: int, bob: int, caplog: pytest.LogCaptureFixture
) -> None:
    """The endpoint runs in a threadpool thread; the id bound by the middleware gets there."""
    client.post(
        "/transfers",
        json={"from_account_id": alice, "to_account_id": bob, "amount_cents": 2_500},
        headers={**key_header(), "X-Request-ID": "trace-t1"},
    )

    formatter = logging.getLogger().handlers[0].formatter
    assert formatter is not None
    lines = [json.loads(formatter.format(r)) for r in caplog.records if r.name.startswith("ledger")]
    assert [line["event"] for line in lines] == ["transfer.committed", "request.completed"]
    assert {line["request_id"] for line in lines} == {"trace-t1"}


# ---------------------------------------------------------------- lock timeout


@pytest.fixture
def impatient_client(settings: Settings) -> Iterator[TestClient]:
    """The API with a 100 ms lock_timeout, so a blocked transfer gives up quickly."""
    with TestClient(create_app(settings.model_copy(update={"db_lock_timeout_ms": 100}))) as c:
        yield c


def test_lock_timeout_is_503_with_retry_after_and_changes_nothing(
    impatient_client: TestClient, owner_conn: Conn, alice: int, bob: int
) -> None:
    before = snapshot(owner_conn)
    # Another transaction holds bob's row lock and does not let go.
    owner_conn.execute("SELECT 1 FROM accounts WHERE id = %s FOR UPDATE", (bob,))

    resp = transfer(impatient_client, alice, bob, 2_500, key="k1")

    assert_problem(resp, 503, "lock-timeout")
    assert resp.headers["Retry-After"] == "1"
    assert snapshot(owner_conn) == before  # also ends the transaction holding the lock
    # Rolled back with everything else, so the key was not used up: the retry goes through.
    assert transfer(impatient_client, alice, bob, 2_500, key="k1").status_code == 201
