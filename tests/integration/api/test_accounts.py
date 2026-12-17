from typing import Any

import pytest
from fastapi.testclient import TestClient

from ledger.errors import PROBLEM_JSON, PROBLEM_TYPE_BASE
from tests.pg import Conn


def _create(client: TestClient, **body: Any) -> dict[str, Any]:
    resp = client.post("/accounts", json={"name": "Alice", "currency": "USD", **body})
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()
    return data


def assert_problem(resp: Any, status: int, slug: str | None) -> dict[str, Any]:
    assert resp.status_code == status
    assert resp.headers["content-type"] == PROBLEM_JSON
    body: dict[str, Any] = resp.json()
    assert body["status"] == status
    assert body["type"] == (PROBLEM_TYPE_BASE + slug if slug else "about:blank")
    assert body["title"]
    return body


# ---------------------------------------------------------------- create


def test_create_account(client: TestClient) -> None:
    resp = client.post("/accounts", json={"name": "Alice", "currency": "EUR"})

    assert resp.status_code == 201
    body = resp.json()
    assert resp.headers["location"] == f"/accounts/{body['id']}"
    assert body["name"] == "Alice"
    assert body["currency"] == "EUR"
    assert body["balance_cents"] == 0
    assert body["allow_overdraft"] is False
    assert body["is_system"] is False
    assert body["created_at"]


def test_create_account_is_persisted(client: TestClient, owner_conn: Conn) -> None:
    body = _create(client, name="  Bob  ", allow_overdraft=True)
    row = owner_conn.execute(
        "SELECT name, currency, allow_overdraft, balance_cents, is_system FROM accounts"
        " WHERE id = %s",
        (body["id"],),
    ).fetchone()
    assert row == ("Bob", "USD", True, 0, False)


def test_ids_are_assigned_by_the_database(client: TestClient) -> None:
    first, second = _create(client), _create(client)
    assert second["id"] > first["id"]


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"currency": "USD"}, "name"),
        ({"name": "a"}, "currency"),
        ({"name": "", "currency": "USD"}, "name"),
        ({"name": "a", "currency": "usd"}, "currency"),
        ({"name": "a", "currency": 840}, "currency"),
        ({"name": "a", "currency": "USD", "allow_overdraft": "true"}, "allow_overdraft"),
        # Money can only enter by a transfer, never by creating an account with a balance.
        ({"name": "a", "currency": "USD", "balance_cents": 100}, "balance_cents"),
        ({"name": "a", "currency": "USD", "is_system": True}, "is_system"),
    ],
)
def test_create_account_rejects_invalid_body(
    client: TestClient, owner_conn: Conn, body: dict[str, Any], field: str
) -> None:
    before = owner_conn.execute("SELECT count(*) FROM accounts").fetchone()

    problem = assert_problem(client.post("/accounts", json=body), 422, "validation-error")

    assert any(e["loc"][-1] == field for e in problem["errors"]), problem["errors"]
    assert "input" not in problem["errors"][0]  # the request is not echoed back
    assert owner_conn.execute("SELECT count(*) FROM accounts").fetchone() == before


def test_create_account_rejects_malformed_json(client: TestClient) -> None:
    resp = client.post(
        "/accounts", content=b'{"name": "a",', headers={"content-type": "application/json"}
    )
    problem = assert_problem(resp, 422, "validation-error")
    assert problem["errors"][0]["type"] == "json_invalid"


# ---------------------------------------------------------------- read


def test_get_account(client: TestClient) -> None:
    created = _create(client)
    resp = client.get(f"/accounts/{created['id']}")
    assert resp.status_code == 200
    assert resp.json() == created


def test_get_seeded_system_account(client: TestClient) -> None:
    body = client.get("/accounts/1").json()
    assert body["is_system"] is True
    assert body["allow_overdraft"] is True


def test_get_balance(client: TestClient) -> None:
    created = _create(client, currency="GBP")
    resp = client.get(f"/accounts/{created['id']}/balance")
    assert resp.status_code == 200
    assert resp.json() == {"account_id": created["id"], "currency": "GBP", "balance_cents": 0}


@pytest.mark.parametrize("suffix", ["", "/balance"])
def test_missing_account_is_404_problem(client: TestClient, suffix: str) -> None:
    resp = client.get(f"/accounts/999999{suffix}")
    problem = assert_problem(resp, 404, "account-not-found")
    assert problem["detail"] == "Account 999999 does not exist."
    assert problem["instance"] == f"/accounts/999999{suffix}"


@pytest.mark.parametrize("account_id", ["abc", "0", "-1", str(2**63), "1.5"])
def test_invalid_account_id_is_422_problem(client: TestClient, account_id: str) -> None:
    # 2**63 would overflow BIGINT inside Postgres; it must be rejected before the query.
    assert_problem(client.get(f"/accounts/{account_id}"), 422, "validation-error")


def test_largest_bigint_id_is_a_clean_404(client: TestClient) -> None:
    assert_problem(client.get(f"/accounts/{2**63 - 1}"), 404, "account-not-found")
