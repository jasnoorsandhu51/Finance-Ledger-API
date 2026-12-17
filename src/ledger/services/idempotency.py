"""Idempotency keys: steps 1, 2 and 6 of the transfer algorithm (ADR 0003).

All three run in the same database transaction as the write they protect, so the
key row and the ledger entries commit together or not at all.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from psycopg import errors as pg_errors
from sqlalchemy import Connection, func, insert, select
from sqlalchemy.exc import IntegrityError

from ledger.errors import (
    IdempotencyKeyInUseError,
    IdempotencyKeyRequiredError,
    IdempotencyKeyReusedError,
    InvalidIdempotencyKeyError,
)
from ledger.tables import idempotency_keys

HEADER = "Idempotency-Key"
REPLAYED_HEADER = "Idempotent-Replayed"

# Visible ASCII only: the key is logged and compared byte for byte.
_KEY_RE = re.compile(r"[\x21-\x7e]{1,255}")


@dataclass(frozen=True)
class SavedResponse:
    status: int
    body: dict[str, Any]


def validate_key(key: str | None) -> str:
    if key is None:
        raise IdempotencyKeyRequiredError()
    if not _KEY_RE.fullmatch(key):
        raise InvalidIdempotencyKeyError()
    return key


def canonical_json(value: Any) -> bytes:
    """One byte representation per JSON value: sorted keys, no whitespace.

    Used for the request hash and for every idempotent response body, so a replay
    (rebuilt from JSONB, which does not keep key order) is byte-identical.
    """
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def request_hash(method: str, path: str, body: dict[str, Any]) -> str:
    """sha256 of method, path and the canonical *validated* body.

    Hashing the validated model, not the raw bytes, means key order, whitespace and
    an explicit default (`"description": null`) do not make a retry look different.
    """
    payload = method.upper().encode() + b"\n" + path.encode() + b"\n" + canonical_json(body)
    return hashlib.sha256(payload).hexdigest()


def acquire(conn: Connection, key: str) -> None:
    """Step 1: claim the key for this transaction, or fail fast if another request has it.

    Transaction-scoped (`_xact_`): released by COMMIT/ROLLBACK, never leaked on a pooled
    connection, and safe behind PgBouncer in transaction mode. `try` = do not wait: a
    concurrent duplicate gets 409 at once instead of holding a connection.
    """
    acquired = conn.execute(
        select(func.pg_try_advisory_xact_lock(func.hashtextextended(key, 0)))
    ).scalar_one()
    if not acquired:
        raise IdempotencyKeyInUseError()


def find(conn: Connection, key: str, req_hash: str) -> SavedResponse | None:
    """Step 2: the saved response for this key, if a request with it already committed."""
    row = conn.execute(
        select(
            idempotency_keys.c.request_hash,
            idempotency_keys.c.response_status,
            idempotency_keys.c.response_body,
        ).where(idempotency_keys.c.key == key)
    ).one_or_none()
    if row is None:
        return None
    if row.request_hash != req_hash:
        raise IdempotencyKeyReusedError()
    return SavedResponse(status=row.response_status, body=row.response_body)


def save(
    conn: Connection,
    key: str,
    req_hash: str,
    response: SavedResponse,
    transaction_id: UUID | None,
) -> None:
    """Step 6: record the response, in the same transaction as the ledger writes.

    The primary key is the last line of defence: if two requests with one key ever got
    past step 1 together, the second INSERT fails here and its whole transfer rolls back.
    """
    try:
        conn.execute(
            insert(idempotency_keys).values(
                key=key,
                request_hash=req_hash,
                response_status=response.status,
                response_body=response.body,
                transaction_id=transaction_id,
            )
        )
    except IntegrityError as exc:
        if isinstance(exc.orig, pg_errors.UniqueViolation):
            raise IdempotencyKeyInUseError() from exc
        raise
