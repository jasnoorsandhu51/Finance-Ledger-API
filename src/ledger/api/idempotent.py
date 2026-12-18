"""Steps 1, 2 and 6 around a money-moving write, shared by every such endpoint (ADR 0003)."""

import time
from collections.abc import Callable

from fastapi import Response
from pydantic import BaseModel
from sqlalchemy import Connection
from structlog.stdlib import BoundLogger

from ledger.db import Database
from ledger.errors import IdempotencyKeyInUseError, IdempotencyKeyReusedError, ProblemError
from ledger.schemas import Transaction
from ledger.services import idempotency
from ledger.services.idempotency import SavedResponse

_REJECTED_OUTCOMES: dict[type[ProblemError], str] = {
    IdempotencyKeyInUseError: "conflict",
    IdempotencyKeyReusedError: "mismatch",
}


def idempotent_write(
    db: Database,
    *,
    key: str,
    path: str,
    body: BaseModel,
    write: Callable[[Connection], Transaction],
    log: BoundLogger,
    event: str,
) -> Response:
    """Run `write` at most once per key; replay the saved 201 on a retry.

    Logs `<event>.committed`, `<event>.replayed` or `<event>.rejected`, each with the
    idempotency outcome: `new` (the key was not seen before, whether the write then
    committed or was rejected), `replayed`, `conflict` (in flight) or `mismatch`.
    """
    req_hash = idempotency.request_hash("POST", path, body.model_dump(mode="json"))
    start = time.perf_counter()
    try:
        with db.transaction() as conn:
            idempotency.acquire(conn, key)  # 1. one request per key at a time
            saved = idempotency.find(conn, key, req_hash)  # 2. seen it before?
            replayed = saved is not None
            if saved is None:
                tx = write(conn)  # lock, validate, write
                saved = SavedResponse(status=201, body=tx.model_dump(mode="json"))
                idempotency.save(conn, key, req_hash, saved, tx.id)  # 6. same transaction
    except ProblemError as exc:
        # Rolled back: no entries and no key row, so the key can be retried.
        log.info(
            f"{event}.rejected",
            reason=exc.slug,
            idempotency=_REJECTED_OUTCOMES.get(type(exc), "new"),
            duration_ms=_ms_since(start),
        )
        raise

    # Only now is it durable (the deferred sum-to-zero check passed at COMMIT).
    log.info(
        f"{event}.replayed" if replayed else f"{event}.committed",
        idempotency="replayed" if replayed else "new",
        transaction_id=saved.body["id"],
        duration_ms=_ms_since(start),
    )
    headers = {"Location": f"/transactions/{saved.body['id']}"}
    if replayed:
        headers[idempotency.REPLAYED_HEADER] = "true"
    # Rendered with canonical_json both times, so a replay is byte-identical.
    return Response(
        content=idempotency.canonical_json(saved.body),
        status_code=saved.status,
        media_type="application/json",
        headers=headers,
    )


def _ms_since(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 2)
