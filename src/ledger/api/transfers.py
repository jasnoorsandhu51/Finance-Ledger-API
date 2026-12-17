import time

import structlog
from fastapi import APIRouter, Response, status

from ledger.api.deps import DatabaseDep, IdempotencyKeyDep
from ledger.errors import ProblemError, problem_responses
from ledger.schemas import Transaction, TransferCreate
from ledger.services import idempotency
from ledger.services.idempotency import SavedResponse
from ledger.services.transfers import post_transfer

router = APIRouter(tags=["transfers"])

_log = structlog.stdlib.get_logger("ledger.transfers")

PATH = "/transfers"


@router.post(
    PATH,
    status_code=status.HTTP_201_CREATED,
    response_model=Transaction,
    responses=problem_responses(400, 404, 409, 422),
)
def create_transfer(body: TransferCreate, key: IdempotencyKeyDep, db: DatabaseDep) -> Response:
    req_hash = idempotency.request_hash("POST", PATH, body.model_dump(mode="json"))
    log = _log.bind(
        idempotency_key=key,
        from_account_id=body.from_account_id,
        to_account_id=body.to_account_id,
        amount_cents=body.amount_cents,
    )
    start = time.perf_counter()
    try:
        with db.transaction() as conn:
            idempotency.acquire(conn, key)  # 1. one request per key at a time
            saved = idempotency.find(conn, key, req_hash)  # 2. seen it before?
            replayed = saved is not None
            if saved is None:
                tx = post_transfer(conn, body)  # 3-5. lock, validate, write
                saved = SavedResponse(status=201, body=tx.model_dump(mode="json"))
                idempotency.save(conn, key, req_hash, saved, tx.id)  # 6. same transaction
    except ProblemError as exc:
        # Rolled back: no entries and no key row, so the key can be retried.
        log.info("transfer.rejected", reason=exc.slug, duration_ms=_ms_since(start))
        raise

    # Only now is it durable (the deferred sum-to-zero check passed at COMMIT).
    log.info(
        "transfer.replayed" if replayed else "transfer.committed",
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
