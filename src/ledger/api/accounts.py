from typing import Annotated

from fastapi import APIRouter, Path, Response, status

from ledger.api.deps import DatabaseDep
from ledger.errors import problem_responses
from ledger.schemas import Account, AccountCreate, AccountId, Balance
from ledger.services import accounts as service

router = APIRouter(prefix="/accounts", tags=["accounts"])

AccountIdPath = Annotated[AccountId, Path()]


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses=problem_responses(422),
)
def create_account(body: AccountCreate, db: DatabaseDep, response: Response) -> Account:
    with db.transaction() as conn:
        account = service.create_account(conn, body)
    # Committed before the response is built: a 201 is only sent for a durable row.
    response.headers["Location"] = f"/accounts/{account.id}"
    return account


@router.get("/{account_id}", responses=problem_responses(404, 422))
def get_account(account_id: AccountIdPath, db: DatabaseDep) -> Account:
    with db.transaction() as conn:
        return service.get_account(conn, account_id)


@router.get("/{account_id}/balance", responses=problem_responses(404, 422))
def get_balance(account_id: AccountIdPath, db: DatabaseDep) -> Balance:
    with db.transaction() as conn:
        account = service.get_account(conn, account_id)
    return Balance(
        account_id=account.id, currency=account.currency, balance_cents=account.balance_cents
    )
