"""Helpers for tests that drive the API over HTTP."""

import uuid
from typing import Any

import httpx2 as httpx
from fastapi.testclient import TestClient

from ledger.errors import PROBLEM_JSON, PROBLEM_TYPE_BASE

SYSTEM_ACCOUNT_ID = 1  # seeded by migration 0004: USD funding account, may go negative


def assert_problem(resp: httpx.Response, status: int, slug: str | None) -> dict[str, Any]:
    assert resp.status_code == status, resp.text
    assert resp.headers["content-type"] == PROBLEM_JSON
    body: dict[str, Any] = resp.json()
    assert body["status"] == status
    assert body["type"] == (PROBLEM_TYPE_BASE + slug if slug else "about:blank")
    assert body["title"]
    return body


def create_account(client: TestClient, **body: Any) -> dict[str, Any]:
    resp = client.post("/accounts", json={"name": "Alice", "currency": "USD", **body})
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()
    return data


def key_header(key: str | None = None) -> dict[str, str]:
    return {"Idempotency-Key": str(uuid.uuid4()) if key is None else key}


def transfer(
    client: TestClient, src: int, dst: int, amount: int, *, key: str | None = None, **extra: Any
) -> httpx.Response:
    """POST /transfers with the given Idempotency-Key, or a fresh one."""
    return client.post(
        "/transfers",
        json={"from_account_id": src, "to_account_id": dst, "amount_cents": amount, **extra},
        headers=key_header(key),
    )


def fund(client: TestClient, account_id: int, amount: int) -> dict[str, Any]:
    """Bring money into the ledger: a transfer from the system funding account."""
    resp = transfer(client, SYSTEM_ACCOUNT_ID, account_id, amount)
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()
    return data


def balance(client: TestClient, account_id: int) -> int:
    resp = client.get(f"/accounts/{account_id}/balance")
    assert resp.status_code == 200, resp.text
    return int(resp.json()["balance_cents"])


def reverse(
    client: TestClient, transaction_id: str, *, key: str | None = None, **body: Any
) -> httpx.Response:
    """POST /transactions/{id}/reversals with the given Idempotency-Key, or a fresh one."""
    return client.post(
        f"/transactions/{transaction_id}/reversals",
        json=body or None,
        headers=key_header(key),
    )
