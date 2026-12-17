"""Pure property tests (no database): input parsing and encodings, over arbitrary input."""

import string
import unicodedata
from typing import Any

from hypothesis import example, given
from hypothesis import strategies as st
from pydantic import ValidationError

from ledger.errors import InvalidCursorError
from ledger.pagination import decode_cursor, encode_cursor
from ledger.schemas import AccountCreate
from ledger.services.idempotency import request_hash

BIGINT_MAX = 2**63 - 1


@given(st.text())
@example("0\x1f")  # the case the state machine found: \x1f is whitespace to str.strip()
@example("\u3000Alice\u00a0")  # Unicode spaces, stripped by both
def test_accepted_name_is_the_stripped_input(raw: str) -> None:
    """Whatever name the API accepts is exactly `raw.strip()`: no hidden characters kept."""
    try:
        account = AccountCreate.model_validate({"name": raw, "currency": "USD"})
    except ValidationError:
        return
    assert account.name == raw.strip()
    assert not any(unicodedata.category(c) == "Cc" for c in account.name)


@given(st.integers(min_value=1, max_value=BIGINT_MAX))
def test_cursor_round_trips(last_id: int) -> None:
    assert decode_cursor(encode_cursor(last_id)) == last_id


@given(st.text(max_size=40) | st.text(string.ascii_letters + string.digits + "-_=", max_size=40))
def test_any_cursor_decodes_to_an_id_or_400(cursor: str) -> None:
    """Never a 500: arbitrary input is a valid id or an InvalidCursorError."""
    try:
        last_id = decode_cursor(cursor)
    except InvalidCursorError:
        return
    assert 1 <= last_id <= BIGINT_MAX
    assert encode_cursor(last_id) == cursor  # one cursor per id


json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(),
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(), inner, max_size=3),
    max_leaves=10,
)


@given(st.dictionaries(st.text(), json_values, max_size=6), st.data())
def test_request_hash_ignores_key_order(body: dict[str, Any], data: st.DataObject) -> None:
    """A retry whose JSON lists the fields in another order is the same request."""
    shuffled = dict(data.draw(st.permutations(list(body.items()))))
    assert request_hash("POST", "/transfers", shuffled) == request_hash("POST", "/transfers", body)
