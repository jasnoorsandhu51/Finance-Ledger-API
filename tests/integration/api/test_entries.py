"""GET /accounts/{id}/entries: keyset pagination, newest first, with running balance."""

from itertools import pairwise
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ledger.pagination import encode_cursor
from tests.http import (
    SYSTEM_ACCOUNT_ID,
    assert_problem,
    balance,
    create_account,
    fund,
    transfer,
)
from tests.pg import Conn


@pytest.fixture
def alice(client: TestClient) -> int:
    return int(create_account(client, name="Alice")["id"])


@pytest.fixture
def bob(client: TestClient) -> int:
    return int(create_account(client, name="Bob")["id"])


def page(client: TestClient, account_id: int, **params: Any) -> dict[str, Any]:
    resp = client.get(f"/accounts/{account_id}/entries", params=params)
    assert resp.status_code == 200, resp.text
    data: dict[str, Any] = resp.json()
    return data


def walk(
    client: TestClient, account_id: int, limit: int, between_pages: Any = None
) -> list[dict[str, Any]]:
    """Follow next_cursor to the end; return every entry seen, in order."""
    items: list[dict[str, Any]] = []
    params: dict[str, Any] = {"limit": limit}
    for _ in range(1_000):  # a cursor that never advances must fail, not hang
        data = page(client, account_id, **params)
        assert len(data["items"]) <= limit
        items += data["items"]
        if data["next_cursor"] is None:
            return items
        assert len(data["items"]) == limit  # only the last page may be short
        if between_pages:
            between_pages()
        params["cursor"] = data["next_cursor"]
    pytest.fail("pagination never reached the last page")


def ids(items: list[dict[str, Any]]) -> list[int]:
    return [item["id"] for item in items]


def seed_entries(owner_conn: Conn, account_id: int, n: int) -> list[int]:
    """n one-cent transactions into `account_id` from the system account, in one statement.

    Raw SQL as the owner, so 1,000 entries take milliseconds. Cached balances are not
    updated: these tests are about paging, not money.
    """
    owner_conn.execute(
        """
        WITH tx AS (
            INSERT INTO transactions (kind) SELECT 'transfer' FROM generate_series(1, %(n)s)
            RETURNING id
        )
        INSERT INTO entries (transaction_id, account_id, amount_cents)
        SELECT tx.id, leg.account_id, leg.amount FROM tx,
               (VALUES (%(system)s::bigint, -1), (%(account)s::bigint, 1)) leg(account_id, amount)
        """,
        {"n": n, "system": SYSTEM_ACCOUNT_ID, "account": account_id},
    )
    owner_conn.commit()
    rows = owner_conn.execute(
        "SELECT id FROM entries WHERE account_id = %s ORDER BY id DESC", (account_id,)
    ).fetchall()
    owner_conn.rollback()
    return [row[0] for row in rows]


# ---------------------------------------------------------------- shape


def test_lists_entries_newest_first(client: TestClient, alice: int, bob: int) -> None:
    funding = fund(client, alice, 10_000)
    spend = transfer(client, alice, bob, 2_500).json()

    data = page(client, alice)

    assert data["next_cursor"] is None
    assert [(e["transaction_id"], e["amount_cents"]) for e in data["items"]] == [
        (spend["id"], -2_500),
        (funding["id"], 10_000),
    ]
    assert set(data["items"][0]) == {
        "id",
        "transaction_id",
        "amount_cents",
        "balance_after_cents",
        "created_at",
    }


def test_account_with_no_entries_is_an_empty_page(client: TestClient, alice: int) -> None:
    assert page(client, alice) == {"items": [], "next_cursor": None}


def test_unknown_account_is_404(client: TestClient) -> None:
    assert_problem(client.get("/accounts/999/entries"), 404, "account-not-found")


def test_default_limit_is_50(client: TestClient, owner_conn: Conn, alice: int) -> None:
    seed_entries(owner_conn, alice, 51)
    data = page(client, alice)
    assert len(data["items"]) == 50
    assert data["next_cursor"] is not None


def test_exactly_one_full_page_has_no_next_cursor(
    client: TestClient, owner_conn: Conn, alice: int
) -> None:
    """limit + 1 is fetched to know there is more; with exactly `limit` there isn't."""
    seed_entries(owner_conn, alice, 5)
    assert page(client, alice, limit=5)["next_cursor"] is None


# ---------------------------------------------------------------- running balance


def test_running_balance_is_the_balance_after_each_entry(
    client: TestClient, alice: int, bob: int
) -> None:
    fund(client, alice, 10_000)
    for amount in (100, 2_000, 37, 5_000):
        transfer(client, alice, bob, amount)
    fund(client, alice, 1)

    items = walk(client, alice, limit=2)  # across page boundaries too

    # Newest first: the newest entry's balance is the account's balance now, and each
    # older one is that minus the amounts in between.
    assert items[0]["balance_after_cents"] == balance(client, alice) == 2_864
    for newer, older in pairwise(items):
        assert older["balance_after_cents"] == newer["balance_after_cents"] - newer["amount_cents"]
    assert items[-1]["balance_after_cents"] == items[-1]["amount_cents"] == 10_000


# ---------------------------------------------------------------- walking every page


def test_paging_1000_entries_returns_each_once_in_order(
    client: TestClient, owner_conn: Conn, alice: int
) -> None:
    expected = seed_entries(owner_conn, alice, 1_000)

    seen = ids(walk(client, alice, limit=37))

    assert seen == expected  # every entry, once, newest first (28 pages)


def test_walk_is_stable_while_new_entries_arrive(
    client: TestClient, owner_conn: Conn, alice: int
) -> None:
    """New entries get higher ids, so they land before the walk's starting point."""
    expected = seed_entries(owner_conn, alice, 100)

    seen = ids(walk(client, alice, limit=7, between_pages=lambda: fund(client, alice, 1)))

    assert seen == expected
    # 15 pages, so 14 entries arrived mid-walk; a fresh walk starts with them.
    assert ids(walk(client, alice, limit=100))[14:] == expected


def test_cursor_is_opaque_but_stable(client: TestClient, owner_conn: Conn, alice: int) -> None:
    ids = seed_entries(owner_conn, alice, 10)
    first = page(client, alice, limit=3)
    assert first["next_cursor"] == encode_cursor(ids[2])
    # The same cursor gives the same page every time.
    second = page(client, alice, limit=3, cursor=first["next_cursor"])
    assert second == page(client, alice, limit=3, cursor=first["next_cursor"])
    assert [e["id"] for e in second["items"]] == ids[3:6]


# ---------------------------------------------------------------- bad input


@pytest.mark.parametrize("limit", ["0", "101", "-1", "abc", "1.5"])
def test_bad_limit_is_422(client: TestClient, alice: int, limit: str) -> None:
    resp = client.get(f"/accounts/{alice}/entries", params={"limit": limit})
    assert_problem(resp, 422, "validation-error")


@pytest.mark.parametrize("cursor", ["", "not-a-cursor!", "MA", encode_cursor(5) + "=="])
def test_bad_cursor_is_400(client: TestClient, alice: int, cursor: str) -> None:
    resp = client.get(f"/accounts/{alice}/entries", params={"cursor": cursor})
    assert_problem(resp, 400, "invalid-cursor")


def test_openapi_documents_the_page(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    op = spec["paths"]["/accounts/{account_id}/entries"]["get"]
    assert {p["name"] for p in op["parameters"]} == {"account_id", "limit", "cursor"}
    assert {"200", "400", "404", "422"} <= set(op["responses"])
    assert set(spec["components"]["schemas"]["EntryPage"]["properties"]) == {
        "items",
        "next_cursor",
    }
