from typing import Annotated

from fastapi import Depends, Header, Request

from ledger.db import Database
from ledger.services import idempotency


def get_db(request: Request) -> Database:
    db: Database = request.app.state.db
    return db


DatabaseDep = Annotated[Database, Depends(get_db)]


def idempotency_key(
    key: Annotated[
        str | None,
        Header(
            alias=idempotency.HEADER,
            description=(
                "**Required.** 1 to 255 visible ASCII characters, unique per logical request "
                "(e.g. a UUID). Retrying with the same key and body replays the first "
                "response instead of moving money again. Keys are kept for at least 24 h."
            ),
        ),
    ] = None,
) -> str:
    # Optional in the signature so a missing header is our 400, not FastAPI's 422.
    return idempotency.validate_key(key)


IdempotencyKeyDep = Annotated[str, Depends(idempotency_key)]
