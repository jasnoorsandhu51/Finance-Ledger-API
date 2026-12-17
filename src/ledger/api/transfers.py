import time

import structlog
from fastapi import APIRouter, Response, status

from ledger.api.deps import DatabaseDep
from ledger.errors import ProblemError, problem_responses
from ledger.schemas import Transaction, TransferCreate
from ledger.services.transfers import post_transfer

router = APIRouter(tags=["transfers"])

_log = structlog.stdlib.get_logger("ledger.transfers")


@router.post(
    "/transfers",
    status_code=status.HTTP_201_CREATED,
    responses=problem_responses(404, 422),
)
def create_transfer(body: TransferCreate, db: DatabaseDep, response: Response) -> Transaction:
    log = _log.bind(
        from_account_id=body.from_account_id,
        to_account_id=body.to_account_id,
        amount_cents=body.amount_cents,
    )
    start = time.perf_counter()
    try:
        with db.transaction() as conn:
            tx = post_transfer(conn, body)
    except ProblemError as exc:
        # A business rejection: rolled back, nothing written. Logged with its type so
        # rejections can be counted by reason.
        log.info("transfer.rejected", reason=exc.slug, duration_ms=_ms_since(start))
        raise

    # Only now is the transfer durable (the deferred sum-to-zero check passed at COMMIT).
    log.info("transfer.committed", transaction_id=str(tx.id), duration_ms=_ms_since(start))
    response.headers["Location"] = f"/transactions/{tx.id}"
    return tx


def _ms_since(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 2)
