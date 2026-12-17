import structlog
from fastapi import APIRouter, Response, status

from ledger.api.deps import DatabaseDep, IdempotencyKeyDep
from ledger.api.idempotent import idempotent_write
from ledger.errors import problem_responses
from ledger.schemas import Transaction, TransferCreate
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
    log = _log.bind(
        idempotency_key=key,
        from_account_id=body.from_account_id,
        to_account_id=body.to_account_id,
        amount_cents=body.amount_cents,
    )
    return idempotent_write(
        db,
        key=key,
        path=PATH,
        body=body,
        write=lambda conn: post_transfer(conn, body),
        log=log,
        event="transfer",
    )
