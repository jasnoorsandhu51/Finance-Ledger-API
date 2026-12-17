"""The only way the API locks account rows."""

from collections.abc import Iterable
from typing import Any

from sqlalchemy import Connection, Select, select

from ledger.schemas import Account
from ledger.tables import accounts


def lock_accounts(conn: Connection, account_ids: Iterable[int]) -> dict[int, Account]:
    """`SELECT ... FOR UPDATE` the given accounts, always in ascending id order.

    Two transfers that lock the same pair in opposite orders (A then B, B then A) can
    each hold one lock and wait for the other: a deadlock. If every transaction locks
    in one global order, the one that gets the lower id first also gets the higher one.

    Rows are locked in the order the query returns them (Postgres's LockRows step sits
    above the sort), so ORDER BY id fixes the lock order whatever order the ids are
    given in. id never changes, so a concurrent update cannot reorder the result.

    Ids with no account are simply absent from the result; the caller decides.
    """
    rows = conn.execute(lock_statement(account_ids)).mappings()
    return {row["id"]: Account.model_validate(row) for row in rows}


def lock_statement(account_ids: Iterable[int]) -> Select[Any]:
    return (
        select(accounts)
        .where(accounts.c.id.in_(sorted(set(account_ids))))
        .order_by(accounts.c.id)
        .with_for_update()
    )
