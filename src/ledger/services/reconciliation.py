"""Reconciliation: prove the cached balances agree with the entries (`ledger reconcile`).

Entries are the source of truth; `accounts.balance_cents` is a projection of them
(ADR 0002). This recomputes everything from the entries and reports any difference.
"""

from uuid import UUID

from pydantic import BaseModel, computed_field
from sqlalchemy import Connection, func, select

from ledger.db import Database
from ledger.tables import accounts, entries, transactions


class BalanceMismatch(BaseModel):
    account_id: int
    balance_cents: int  # the cached balance
    entries_cents: int  # SUM of the account's entries
    diff_cents: int  # balance_cents - entries_cents


class UnbalancedTransaction(BaseModel):
    transaction_id: UUID
    sum_cents: int  # should be 0
    entry_count: int  # should be >= 2


class Checked(BaseModel):
    accounts: int
    transactions: int
    entries: int


class ReconciliationReport(BaseModel):
    checked: Checked
    ledger_total_cents: int  # SUM of every balance; money only moves, so it should be 0
    balance_mismatches: list[BalanceMismatch]
    unbalanced_transactions: list[UnbalancedTransaction]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ok(self) -> bool:
        return (
            not self.balance_mismatches
            and not self.unbalanced_transactions
            and self.ledger_total_cents == 0
        )


def run(db: Database) -> ReconciliationReport:
    """Reconcile in one REPEATABLE READ snapshot, so the checks agree with each other
    even while transfers keep committing."""
    with db.snapshot() as conn:
        return reconcile(conn)


def reconcile(conn: Connection) -> ReconciliationReport:
    """Run the checks on `conn`. They agree with each other only if `conn` is a
    snapshot (use `run`).

    SUM(bigint) is NUMERIC in Postgres and arrives as Decimal; int() keeps it exact.
    No cast to BIGINT in SQL: a corrupted ledger must be reported, not overflow.
    """
    per_account = (
        select(entries.c.account_id, func.sum(entries.c.amount_cents).label("total"))
        .group_by(entries.c.account_id)
        .subquery()
    )
    entries_total = func.coalesce(per_account.c.total, 0)
    mismatches = conn.execute(
        select(accounts.c.id, accounts.c.balance_cents, entries_total)
        .select_from(accounts.outerjoin(per_account, per_account.c.account_id == accounts.c.id))
        .where(accounts.c.balance_cents != entries_total)
        .order_by(accounts.c.id)
    ).all()

    # LEFT JOIN from transactions, so one with no entries at all is reported too.
    tx_sum = func.coalesce(func.sum(entries.c.amount_cents), 0)
    tx_entries = func.count(entries.c.id)
    unbalanced = conn.execute(
        select(transactions.c.id, tx_sum, tx_entries)
        .select_from(transactions.outerjoin(entries, entries.c.transaction_id == transactions.c.id))
        .group_by(transactions.c.id)
        .having((tx_sum != 0) | (tx_entries < 2))
        .order_by(transactions.c.id)
    ).all()

    total = conn.execute(select(func.coalesce(func.sum(accounts.c.balance_cents), 0))).scalar_one()
    checked = Checked(
        accounts=conn.execute(select(func.count()).select_from(accounts)).scalar_one(),
        transactions=conn.execute(select(func.count()).select_from(transactions)).scalar_one(),
        entries=conn.execute(select(func.count()).select_from(entries)).scalar_one(),
    )

    return ReconciliationReport(
        checked=checked,
        ledger_total_cents=int(total),
        balance_mismatches=[
            BalanceMismatch(
                account_id=account_id,
                balance_cents=balance,
                entries_cents=int(summed),
                diff_cents=balance - int(summed),
            )
            for account_id, balance, summed in mismatches
        ],
        unbalanced_transactions=[
            UnbalancedTransaction(transaction_id=tx_id, sum_cents=int(summed), entry_count=n)
            for tx_id, summed, n in unbalanced
        ],
    )
