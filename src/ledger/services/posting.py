"""Writing a ledger transaction: the one place entries and balances are written.

The caller has already locked every account in `legs` (services/locking.py) and
validated the move. Nothing here commits; the deferred sum-to-zero trigger checks
the entries at the caller's COMMIT.
"""

from collections.abc import Sequence
from typing import Literal
from uuid import UUID

from sqlalchemy import Connection, insert, update

from ledger.schemas import Transaction
from ledger.tables import accounts, entries, transactions

# (account_id, amount_cents): negative = money out of the account, positive = in.
Leg = tuple[int, int]


def write_transaction(
    conn: Connection,
    *,
    kind: Literal["transfer", "reversal"],
    legs: Sequence[Leg],
    description: str | None,
    reverses_id: UUID | None = None,
) -> Transaction:
    tx = (
        conn.execute(
            insert(transactions)
            .values(kind=kind, description=description, reverses_id=reverses_id)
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
                    {"transaction_id": tx["id"], "account_id": account_id, "amount_cents": amount}
                    for account_id, amount in legs
                ]
            )
            .returning(*entries.c)
        )
        .mappings()
        .all()
    )
    for account_id, delta in legs:
        _apply_to_balance(conn, account_id, delta)

    return Transaction.model_validate({**tx, "entries": sorted(entry_rows, key=lambda e: e["id"])})


def _apply_to_balance(conn: Connection, account_id: int, delta: int) -> None:
    # Relative update (balance + delta), on a row this transaction has locked.
    # The DB CHECK (allow_overdraft OR balance_cents >= 0) is the backstop if the
    # caller's funds check were ever wrong.
    conn.execute(
        update(accounts)
        .where(accounts.c.id == account_id)
        .values(balance_cents=accounts.c.balance_cents + delta)
    )
