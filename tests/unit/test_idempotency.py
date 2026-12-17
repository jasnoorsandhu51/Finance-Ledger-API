from datetime import timedelta

import pytest
import typer

from ledger.cli import parse_duration
from ledger.errors import IdempotencyKeyRequiredError, InvalidIdempotencyKeyError
from ledger.services.idempotency import canonical_json, request_hash, validate_key

BODY = {"from_account_id": 2, "to_account_id": 3, "amount_cents": 100, "description": None}


def test_canonical_json_ignores_key_order_and_whitespace() -> None:
    assert canonical_json({"b": 1, "a": [1, {"d": 2, "c": 3}]}) == b'{"a":[1,{"c":3,"d":2}],"b":1}'


def test_canonical_json_keeps_unicode_and_rejects_nan() -> None:
    assert canonical_json({"d": "café"}) == '{"d":"café"}'.encode()
    with pytest.raises(ValueError, match="Out of range float"):
        canonical_json({"x": float("nan")})


def test_request_hash_is_stable_and_hex() -> None:
    h = request_hash("POST", "/transfers", BODY)
    assert h == request_hash("post", "/transfers", dict(reversed(BODY.items())))
    assert len(h) == 64
    assert int(h, 16) >= 0


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("PUT", "/transfers", BODY),
        ("POST", "/transactions/x/reversals", BODY),
        ("POST", "/transfers", {**BODY, "amount_cents": 101}),
        ("POST", "/transfers", {**BODY, "description": ""}),
    ],
)
def test_request_hash_changes_with_method_path_or_body(
    method: str, path: str, body: dict[str, object]
) -> None:
    assert request_hash(method, path, body) != request_hash("POST", "/transfers", BODY)


def test_validate_key() -> None:
    assert validate_key("abc-123") == "abc-123"
    with pytest.raises(IdempotencyKeyRequiredError):
        validate_key(None)
    for bad in ["", " ", "x" * 256, "naïve", "a\nb"]:
        with pytest.raises(InvalidIdempotencyKeyError):
            validate_key(bad)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("90s", timedelta(seconds=90)),
        ("30m", timedelta(minutes=30)),
        ("24h", timedelta(hours=24)),
        ("7d", timedelta(days=7)),
    ],
)
def test_parse_duration(text: str, expected: timedelta) -> None:
    assert parse_duration(text) == expected


@pytest.mark.parametrize("text", ["", "24", "h", "0h", "-1h", "1.5h", "1w", "24 h"])
def test_parse_duration_rejects(text: str) -> None:
    with pytest.raises(typer.BadParameter):
        parse_duration(text)
