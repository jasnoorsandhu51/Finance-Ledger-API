"""Request and response models, and the constrained types they share.

Strictness is set per field (StrictInt, StrictBool, ...) rather than model-wide:
FastAPI validates the *decoded* JSON in Python mode, where a model-wide strict=True
would also reject a UUID or datetime sent as a JSON string.
"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StringConstraints

MAX_AMOUNT_CENTS = 10**12  # 10 billion units of currency per transfer

# Integer cents only: no floats (100.0), no numeric strings ("100"), no bools (True == 1).
AmountCents = Annotated[StrictInt, Field(gt=0, le=MAX_AMOUNT_CENTS)]

# ISO 4217 alphabetic code format. Whether the code is a real currency is not checked:
# an account in a currency with no system funding account can never receive money.
Currency = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Z]{3}$")]

# Postgres TEXT and JSONB cannot store NUL (\u0000); reject it here, not with a DB error.
_NO_NUL = r"^[^\x00]*$"

# A name is a one-line label: no control characters (C0, DEL, C1), NUL included.
# Besides being invisible ("Alice\x1f" looks like "Alice"), some of them (\x1c-\x1f)
# are whitespace to Python's str.strip() but not to the Unicode White_Space set that
# strip_whitespace uses, so the stored name depended on which one you asked.
_NO_CONTROL = r"^[^\x00-\x1f\x7f-\x9f]*$"

AccountName = Annotated[
    str,
    StringConstraints(
        strict=True, strip_whitespace=True, min_length=1, max_length=200, pattern=_NO_CONTROL
    ),
]

# Postgres BIGINT range: a larger id would be a DB error (500) instead of a 422.
_ACCOUNT_ID_RANGE = Field(ge=1, le=2**63 - 1)
# In a path the id arrives as text, so it must be parsed ("42" -> 42).
AccountId = Annotated[int, _ACCOUNT_ID_RANGE]
# In a JSON body it must already be a number: "42" or 42.0 is a client bug, not an id.
StrictAccountId = Annotated[StrictInt, _ACCOUNT_ID_RANGE]

Description = Annotated[str, StringConstraints(strict=True, max_length=500, pattern=_NO_NUL)]


class AccountCreate(BaseModel):
    # Unknown fields are an error, so `"balance_cents": 100` or `"is_system": true` is
    # rejected loudly instead of silently ignored.
    model_config = ConfigDict(extra="forbid")

    name: AccountName
    currency: Currency
    allow_overdraft: StrictBool = False


class Account(BaseModel):
    id: int
    name: str
    currency: str
    allow_overdraft: bool
    is_system: bool
    balance_cents: int
    created_at: datetime


class Balance(BaseModel):
    account_id: int
    currency: str
    balance_cents: int


class TransferCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_account_id: StrictAccountId
    to_account_id: StrictAccountId
    amount_cents: AmountCents
    description: Description | None = None


class Entry(BaseModel):
    id: int
    account_id: int
    # Negative = debit (money out of the account), positive = credit (money in).
    amount_cents: int
    created_at: datetime


class Transaction(BaseModel):
    id: UUID
    kind: Literal["transfer", "reversal"]
    reverses_id: UUID | None
    description: str | None
    created_at: datetime
    entries: list[Entry]


class ReversalCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: Description | None = None


class AccountEntry(BaseModel):
    """One entry in an account's history."""

    id: int
    transaction_id: UUID
    amount_cents: int
    # The account's balance right after this entry was applied.
    balance_after_cents: int
    created_at: datetime


class EntryPage(BaseModel):
    items: list[AccountEntry]
    # Pass as `cursor` to get the next (older) page; null on the last page.
    next_cursor: str | None
