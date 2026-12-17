"""Moving money between two accounts: steps 3 to 5 of the transfer algorithm.

Runs inside the caller's transaction; nothing here commits. If any step raises, the
caller's `db.transaction()` rolls back everything written so far.
"""

from sqlalchemy import Connection

from ledger.errors import (
    AccountNotFoundError,
    CurrencyMismatchError,
    InsufficientFundsError,
    SameAccountError,
)
from ledger.schemas import Transaction, TransferCreate
from ledger.services.locking import lock_accounts
from ledger.services.posting import write_transaction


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
    return write_transaction(
        conn,
        kind="transfer",
        legs=[(src_id, -amount), (dst_id, amount)],
        description=req.description,
    )
