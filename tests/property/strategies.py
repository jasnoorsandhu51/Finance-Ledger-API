"""Hypothesis strategies for ledger inputs. Every value they produce is a *valid* request;
input validation (floats, strings for numbers, ...) has its own example-based tests."""

from dataclasses import dataclass
from typing import Literal

from hypothesis import strategies as st

from ledger.schemas import MAX_AMOUNT_CENTS


@dataclass(frozen=True)
class AccountSpec:
    name: str
    currency: str
    allow_overdraft: bool


# Mostly USD, the currency the system account can fund. EUR accounts exist to hit
# currency-mismatch, and an EUR overdraft account is the only way EUR money appears.
currencies = st.sampled_from(["USD", "USD", "USD", "EUR"])

# Visible ASCII, 1..255: every valid Idempotency-Key. Shrinking pulls keys towards "0",
# so two requests sharing a key happens often, not just in the reuse rule.
keys = st.text(st.characters(min_codepoint=0x21, max_codepoint=0x7E), min_size=1, max_size=255)

# Any Unicode Postgres can store (no NUL, no lone surrogates). It is echoed back in
# the response, stored in JSONB, and must replay byte for byte.
_text = st.characters(codec="utf-8", exclude_characters="\x00")
descriptions = st.none() | st.text(_text, max_size=500)

# Names: no control characters (category Cc), which the API rejects. The API strips
# leading/trailing whitespace; what is left must be 1..200 characters.
_name_text = st.characters(codec="utf-8", exclude_categories=["Cc", "Cs"])
account_specs = st.builds(
    AccountSpec,
    name=st.text(_name_text, min_size=1, max_size=200).filter(lambda s: s.strip() != ""),
    currency=currencies,
    allow_overdraft=st.booleans(),
)

# An amount, or where to put it relative to the source's balance *at the moment of the
# transfer*: exactly the balance, or one cent more. Those are the edges a funds check
# gets wrong with `<` vs `<=`; Hypothesis would rarely hit them with plain integers.
RelativeAmount = Literal["balance", "balance+1"]
amount_specs: st.SearchStrategy[int | RelativeAmount] = st.one_of(
    st.just(1),
    st.integers(min_value=1, max_value=100_000),
    st.just(MAX_AMOUNT_CENTS),
    st.sampled_from(["balance", "balance+1"]),
)


def resolve_amount(spec: int | RelativeAmount, balance: int) -> int:
    match spec:
        case "balance":
            amount = balance
        case "balance+1":
            amount = balance + 1
        case int():
            amount = spec
    return min(max(amount, 1), MAX_AMOUNT_CENTS)  # the API's valid range
