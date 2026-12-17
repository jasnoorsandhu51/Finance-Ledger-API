"""An account's entries, newest first, with keyset pagination."""

from sqlalchemy import BigInteger, Connection, cast, func, select

from ledger.schemas import AccountEntry
from ledger.services.accounts import get_account
from ledger.tables import entries


def list_entries(
    conn: Connection, account_id: int, limit: int, before_id: int | None
) -> tuple[list[AccountEntry], int | None]:
    """Up to `limit` entries with id < `before_id`, newest first.

    Returns the page and the id to continue from (None on the last page).
    """
    get_account(conn, account_id)  # 404 rather than an empty page

    # Running balance: the sum of this entry and every earlier one. The WHERE clause
    # only drops *later* entries (id < before_id), so every sum is still complete.
    # Cast back to BIGINT: SUM(bigint) is NUMERIC, which would reach Python as Decimal.
    # Each value is a balance the account really had, so it fits in BIGINT.
    balance_after = cast(
        func.sum(entries.c.amount_cents).over(order_by=entries.c.id, rows=(None, 0)),
        BigInteger,
    )
    stmt = select(
        entries.c.id,
        entries.c.transaction_id,
        entries.c.amount_cents,
        balance_after.label("balance_after_cents"),
        entries.c.created_at,
    ).where(entries.c.account_id == account_id)
    if before_id is not None:
        stmt = stmt.where(entries.c.id < before_id)
    # One row more than asked for: if it exists, there is a next page.
    stmt = stmt.order_by(entries.c.id.desc()).limit(limit + 1)

    rows = conn.execute(stmt).mappings().all()
    items = [AccountEntry.model_validate(row) for row in rows[:limit]]
    next_before = items[-1].id if len(rows) > limit else None
    return items, next_before
