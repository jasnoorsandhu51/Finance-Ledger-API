from uuid import UUID

from sqlalchemy import Connection, select

from ledger.errors import TransactionNotFoundError
from ledger.schemas import Transaction
from ledger.tables import entries, transactions


def get_transaction(conn: Connection, transaction_id: UUID) -> Transaction:
    tx = (
        conn.execute(select(transactions).where(transactions.c.id == transaction_id))
        .mappings()
        .one_or_none()
    )
    if tx is None:
        raise TransactionNotFoundError(transaction_id)
    entry_rows = (
        conn.execute(
            select(entries).where(entries.c.transaction_id == transaction_id).order_by(entries.c.id)
        )
        .mappings()
        .all()
    )
    return Transaction.model_validate({**tx, "entries": entry_rows})
