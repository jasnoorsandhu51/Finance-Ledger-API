"""Seed the USD system funding account.

Revision ID: 0004
Revises: 0003

Money enters the ledger only by a transfer out of this account, which is allowed to go
negative. Its balance is therefore minus all money in circulation, and the sum of all
balances stays zero.
"""

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"


def upgrade() -> None:
    op.execute("""
        INSERT INTO accounts (name, currency, allow_overdraft, is_system)
        VALUES ('System funding (USD)', 'USD', true, true)
    """)


def downgrade() -> None:
    # Fails (foreign key) once the account has entries: a used ledger cannot be un-seeded.
    op.execute("DELETE FROM accounts WHERE is_system AND currency = 'USD'")
