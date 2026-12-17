from typing import Annotated
from uuid import UUID

import structlog
from fastapi import APIRouter, Body, Response, status

from ledger.api.deps import DatabaseDep, IdempotencyKeyDep
from ledger.api.idempotent import idempotent_write
from ledger.errors import problem_responses
from ledger.schemas import ReversalCreate, Transaction
from ledger.services.reversals import post_reversal
from ledger.services.transactions import get_transaction as fetch_transaction

router = APIRouter(prefix="/transactions", tags=["transactions"])

_log = structlog.stdlib.get_logger("ledger.reversals")


@router.get("/{transaction_id}", responses=problem_responses(404, 422))
def get_transaction(transaction_id: UUID, db: DatabaseDep) -> Transaction:
    with db.transaction() as conn:
        return fetch_transaction(conn, transaction_id)


@router.post(
    "/{transaction_id}/reversals",
    status_code=status.HTTP_201_CREATED,
    response_model=Transaction,
    responses=problem_responses(400, 404, 409, 422),
)
def reverse_transaction(
    transaction_id: UUID,
    key: IdempotencyKeyDep,
    db: DatabaseDep,
    body: Annotated[ReversalCreate | None, Body()] = None,
) -> Response:
    """Post a `reversal` transaction that negates every entry of the original.

    A transaction can be reversed once; a reversal cannot itself be reversed.
    """
    req = body or ReversalCreate()  # no body and `{}` are the same request
    return idempotent_write(
        db,
        key=key,
        # The parsed UUID, not the raw path text: upper and lower case are one request.
        path=f"/transactions/{transaction_id}/reversals",
        body=req,
        write=lambda conn: post_reversal(conn, transaction_id, req),
        log=_log.bind(idempotency_key=key, reverses_id=str(transaction_id)),
        event="reversal",
    )
