"""Request and response models, and the constrained types they share.

Strictness is set per field (StrictInt, StrictBool, ...) rather than model-wide:
FastAPI validates the *decoded* JSON in Python mode, where a model-wide strict=True
would also reject a UUID or datetime sent as a JSON string.
"""

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StringConstraints

MAX_AMOUNT_CENTS = 10**12  # 10 billion units of currency per transfer

# Integer cents only: no floats (100.0), no numeric strings ("100"), no bools (True == 1).
AmountCents = Annotated[StrictInt, Field(gt=0, le=MAX_AMOUNT_CENTS)]

# ISO 4217 alphabetic code format. Whether the code is a real currency is not checked:
# an account in a currency with no system funding account can never receive money.
Currency = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Z]{3}$")]

AccountName = Annotated[
    str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=200)
]

# Postgres BIGINT range: a larger id would be a DB error (500) instead of a 422.
AccountId = Annotated[int, Field(ge=1, le=2**63 - 1)]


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
