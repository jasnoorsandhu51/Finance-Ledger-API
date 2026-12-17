from uuid import UUID

from fastapi import APIRouter

from ledger.api.deps import DatabaseDep
from ledger.errors import problem_responses
from ledger.schemas import Transaction
from ledger.services.transactions import get_transaction as fetch_transaction

router = APIRouter(prefix="/transactions", tags=["transactions"])


@router.get("/{transaction_id}", responses=problem_responses(404, 422))
def get_transaction(transaction_id: UUID, db: DatabaseDep) -> Transaction:
    with db.transaction() as conn:
        return fetch_transaction(conn, transaction_id)
