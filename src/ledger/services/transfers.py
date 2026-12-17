"""Moving money between two accounts: steps 3 to 5 of the transfer algorithm.

Runs inside the caller's transaction; nothing here commits. If any step raises, the
caller's `db.transaction()` rolls back everything written so far.
"""

from sqlalchemy import Connection, insert, update

from ledger.errors import (
    AccountNotFoundError,
    CurrencyMismatchError,
    InsufficientFundsError,
    SameAccountError,
)
from ledger.schemas import Transaction, TransferCreate
from ledger.services.locking import lock_accounts
from ledger.tables import accounts, entries, transactions


def post_transfer(conn: Connection, req: TransferCreate) -> Transaction:
    src_id, dst_id, amount = req.from_account_id, req.to_account_id, req.amount_cents

    # Checked before touching the database: nothing to lock.
    if src_id == dst_id:
        raise SameAccountError(src_id)

    # 3. Lock both rows (ascending id). From here until COMMIT no other transfer can
    #    read-then-change these balances, so the checks below stay true.
    locked = lock_accounts(conn, (src_id, dst_id))

    # 4. Validate against the locked rows.
    for account_id in (src_id, dst_id):
        if account_id not in locked:
            raise AccountNotFoundError(account_id)
    src, dst = locked[src_id], locked[dst_id]
    if src.currency != dst.currency:
        raise CurrencyMismatchError(src.currency, dst.currency)
    if not src.allow_overdraft and src.balance_cents < amount:
        raise InsufficientFundsError(src_id)

    # 5. Write: one transaction, two entries that sum to zero, two balance updates.
    tx = (
        conn.execute(
            insert(transactions)
            .values(kind="transfer", description=req.description)
            .returning(*transactions.c)
        )
        .mappings()
        .one()
    )
    entry_rows = (
        conn.execute(
            insert(entries)
            .values(
                [
                    {"transaction_id": tx["id"], "account_id": src_id, "amount_cents": -amount},
                    {"transaction_id": tx["id"], "account_id": dst_id, "amount_cents": amount},
                ]
            )
            .returning(*entries.c)
        )
        .mappings()
        .all()
    )
    for account_id, delta in ((src_id, -amount), (dst_id, amount)):
        _apply_to_balance(conn, account_id, delta)

    return Transaction.model_validate({**tx, "entries": sorted(entry_rows, key=lambda e: e["id"])})


def _apply_to_balance(conn: Connection, account_id: int, delta: int) -> None:
    # Relative update (balance + delta), on a row this transaction has locked.
    # The DB CHECK (allow_overdraft OR balance_cents >= 0) is the backstop if the
    # funds check above were ever wrong.
    conn.execute(
        update(accounts)
        .where(accounts.c.id == account_id)
        .values(balance_cents=accounts.c.balance_cents + delta)
    )
