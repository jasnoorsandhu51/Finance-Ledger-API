"""Reversing a transaction: a new `reversal` transaction with every entry negated.

History is append-only, so a mistake is corrected by a reversal, never an edit.
Runs inside the caller's transaction; nothing here commits.
"""

from collections import defaultdict
from collections.abc import Sequence
from uuid import UUID

from psycopg import errors as pg_errors
from sqlalchemy import Connection, exists, select
from sqlalchemy.exc import IntegrityError

from ledger.errors import (
    InsufficientFundsError,
    ReversalNotReversibleError,
    TransactionAlreadyReversedError,
)
from ledger.schemas import ReversalCreate, Transaction
from ledger.services.locking import lock_accounts
from ledger.services.posting import Leg, write_transaction
from ledger.services.transactions import get_transaction
from ledger.tables import transactions

_REVERSED_ONCE = "transactions_reverses_id_key"  # UNIQUE (reverses_id)


def post_reversal(conn: Connection, transaction_id: UUID, req: ReversalCreate) -> Transaction:
    # The original and its entries are immutable: safe to read before locking.
    original = get_transaction(conn, transaction_id)
    if original.kind == "reversal":
        raise ReversalNotReversibleError(transaction_id)
    legs = [(e.account_id, -e.amount_cents) for e in original.entries]

    # Lock every account the reversal touches (ascending id, as everywhere).
    locked = lock_accounts(conn, (account_id for account_id, _ in legs))

    # Checked *after* the lock. A concurrent reversal of the same transaction locks
    # the same accounts, so by now it has either committed (and this statement sees
    # it) or not started.
    if is_reversed(conn, transaction_id):
        raise TransactionAlreadyReversedError(transaction_id)

    for account_id, delta in _net_by_account(legs).items():
        account = locked[account_id]  # accounts are never deleted
        if not account.allow_overdraft and account.balance_cents + delta < 0:
            raise InsufficientFundsError(account_id, "reversal")

    try:
        return write_transaction(
            conn,
            kind="reversal",
            legs=legs,
            description=req.description,
            reverses_id=transaction_id,
        )
    except IntegrityError as exc:
        # Backstop: if two reversals ever both passed the check, UNIQUE (reverses_id)
        # stops the second one.
        if (
            isinstance(exc.orig, pg_errors.UniqueViolation)
            and exc.orig.diag.constraint_name == _REVERSED_ONCE
        ):
            raise TransactionAlreadyReversedError(transaction_id) from exc
        raise


def is_reversed(conn: Connection, transaction_id: UUID) -> bool:
    return bool(
        conn.execute(select(exists().where(transactions.c.reverses_id == transaction_id))).scalar()
    )


def _net_by_account(legs: Sequence[Leg]) -> dict[int, int]:
    # A transfer touches each account once, but nothing in the schema says a
    # transaction must, so check the net change per account.
    net: dict[int, int] = defaultdict(int)
    for account_id, delta in legs:
        net[account_id] += delta
    return net
