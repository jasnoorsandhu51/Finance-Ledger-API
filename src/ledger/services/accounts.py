from sqlalchemy import Connection, insert, select

from ledger.errors import AccountNotFoundError
from ledger.schemas import Account, AccountCreate
from ledger.tables import accounts


def create_account(conn: Connection, data: AccountCreate) -> Account:
    # Only the three columns ledger_app may insert; balance and is_system take their
    # DB defaults (0, false), so creating an account can never create money.
    row = (
        conn.execute(
            insert(accounts)
            .values(name=data.name, currency=data.currency, allow_overdraft=data.allow_overdraft)
            .returning(*accounts.c)
        )
        .mappings()
        .one()
    )
    return Account.model_validate(row)


def get_account(conn: Connection, account_id: int) -> Account:
    row = conn.execute(select(accounts).where(accounts.c.id == account_id)).mappings().one_or_none()
    if row is None:
        raise AccountNotFoundError(account_id)
    return Account.model_validate(row)
