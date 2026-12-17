import base64

import pytest

from ledger.errors import InvalidCursorError
from ledger.pagination import decode_cursor, encode_cursor


@pytest.mark.parametrize("entry_id", [1, 9, 37, 1_000, 2**63 - 1])
def test_round_trip(entry_id: int) -> None:
    cursor = encode_cursor(entry_id)
    assert "=" not in cursor  # safe in a query string without escaping
    assert decode_cursor(cursor) == entry_id


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


@pytest.mark.parametrize(
    "cursor",
    [
        pytest.param("", id="empty"),
        pytest.param("!!!", id="not-base64"),
        pytest.param("a", id="truncated"),
        pytest.param(_b64("abc"), id="not-a-number"),
        pytest.param(_b64("0"), id="zero"),
        pytest.param(_b64("-5"), id="negative"),
        pytest.param(_b64("007"), id="leading-zeros"),
        pytest.param(_b64(" 7"), id="whitespace"),
        pytest.param(_b64(str(2**63)), id="beyond-bigint"),
        pytest.param(_b64("é"), id="not-ascii"),
        pytest.param(encode_cursor(42) + "==", id="padded"),
        pytest.param(encode_cursor(42)[:2] + "." + encode_cursor(42)[2:], id="junk-inside"),
        pytest.param("A" * 33, id="too-long"),
    ],
)
def test_rejects_anything_we_did_not_issue(cursor: str) -> None:
    with pytest.raises(InvalidCursorError):
        decode_cursor(cursor)
