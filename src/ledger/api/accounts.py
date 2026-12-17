from typing import Annotated

from fastapi import APIRouter, Path, Query, Response, status

from ledger.api.deps import DatabaseDep
from ledger.errors import problem_responses
from ledger.pagination import decode_cursor, encode_cursor
from ledger.schemas import Account, AccountCreate, AccountId, Balance, EntryPage
from ledger.services import accounts as service
from ledger.services.entries import list_entries as fetch_entries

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


@router.get("/{account_id}/entries", responses=problem_responses(400, 404, 422))
def list_entries(
    account_id: AccountIdPath,
    db: DatabaseDep,
    limit: Annotated[int, Query(ge=1, le=100, description="Page size.")] = 50,
    cursor: Annotated[
        str | None, Query(description="`next_cursor` from the previous page; omit for the first.")
    ] = None,
) -> EntryPage:
    """The account's entries, newest first, with the balance after each one."""
    before_id = None if cursor is None else decode_cursor(cursor)
    with db.transaction() as conn:
        items, next_before = fetch_entries(conn, account_id, limit, before_id)
    return EntryPage(
        items=items, next_cursor=None if next_before is None else encode_cursor(next_before)
    )
