import pytest

from ledger.logging import resolve_request_id


def test_keeps_a_well_formed_incoming_id() -> None:
    assert resolve_request_id("abc-123_X.y") == "abc-123_X.y"


@pytest.mark.parametrize(
    "incoming",
    [None, "", "has space", "x" * 129, 'quote"injection', "line\nbreak"],
)
def test_mints_a_new_id_for_missing_or_unsafe_input(incoming: str | None) -> None:
    rid = resolve_request_id(incoming)
    assert rid != incoming
    assert len(rid) == 32
    int(rid, 16)  # uuid4 hex
