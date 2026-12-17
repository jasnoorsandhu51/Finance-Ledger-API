from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from ledger.schemas import MAX_AMOUNT_CENTS, AccountCreate, AmountCents, TransferCreate

amount = TypeAdapter(AmountCents)


@pytest.mark.parametrize("value", [1, 100, MAX_AMOUNT_CENTS])
def test_amount_accepts_positive_integers_up_to_the_cap(value: int) -> None:
    assert amount.validate_python(value) == value
    assert amount.validate_json(str(value)) == value


@pytest.mark.parametrize(
    "value",
    [
        0,
        -1,
        MAX_AMOUNT_CENTS + 1,
        100.0,  # a float, even a whole one
        100.5,
        "100",  # a numeric string
        True,  # bool is a subclass of int in Python
        None,
    ],
)
def test_amount_rejects_anything_but_a_positive_int(value: Any) -> None:
    with pytest.raises(ValidationError):
        amount.validate_python(value)


@pytest.mark.parametrize("raw", ["100.0", "1e2", '"100"', "true", "0", "-5"])
def test_amount_rejects_non_integer_json(raw: str) -> None:
    with pytest.raises(ValidationError):
        amount.validate_json(raw)


def test_account_create_strips_name_and_defaults_overdraft() -> None:
    a = AccountCreate.model_validate({"name": "  Alice  ", "currency": "EUR"})
    assert (a.name, a.currency, a.allow_overdraft) == ("Alice", "EUR", False)


@pytest.mark.parametrize(
    "body",
    [
        {"name": "", "currency": "USD"},
        {"name": "   ", "currency": "USD"},
        {"name": "x" * 201, "currency": "USD"},
        {"name": 42, "currency": "USD"},
        {"name": "a\x00b", "currency": "USD"},  # Postgres TEXT cannot store NUL
        {"name": "0\x1f", "currency": "USD"},  # control character (found by Hypothesis)
        {"name": "Alice\nBob", "currency": "USD"},
        {"name": "a\x7fb", "currency": "USD"},  # DEL
        {"name": "a\x85b", "currency": "USD"},  # C1 control (NEL) inside the name
        {"name": "a", "currency": "usd"},
        {"name": "a", "currency": "US"},
        {"name": "a", "currency": "USDT"},
        {"name": "a", "currency": "USD", "allow_overdraft": "true"},
        {"name": "a", "currency": "USD", "allow_overdraft": 1},
        {"name": "a", "currency": "USD", "balance_cents": 100},
        {"name": "a", "currency": "USD", "is_system": True},
    ],
)
def test_account_create_rejects(body: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        AccountCreate.model_validate(body)


VALID_TRANSFER = {"from_account_id": 2, "to_account_id": 3, "amount_cents": 100}


def test_transfer_create_accepts_a_valid_body() -> None:
    t = TransferCreate.model_validate({**VALID_TRANSFER, "description": "rent"})
    assert (t.from_account_id, t.to_account_id, t.amount_cents, t.description) == (
        2,
        3,
        100,
        "rent",
    )
    assert TransferCreate.model_validate(VALID_TRANSFER).description is None


@pytest.mark.parametrize(
    "override",
    [
        {"from_account_id": "2"},
        {"to_account_id": 3.0},
        {"to_account_id": 0},
        {"amount_cents": 1.5},
        {"amount_cents": "100"},
        {"amount_cents": False},
        {"description": 7},
        {"description": "x" * 501},
        {"description": "nul\x00inside"},
        {"idempotency_key": "abc"},
    ],
)
def test_transfer_create_rejects(override: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        TransferCreate.model_validate({**VALID_TRANSFER, **override})
