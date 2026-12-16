"""Grant ledger_app exactly what the API needs, and nothing else.

Revision ID: 0003
Revises: 0002

The role itself is created by docker/initdb/01-roles.sh (roles are cluster-wide and
carry a password, so they are provisioning, not schema). Tables are owned by
ledger_owner, so ledger_app has no privilege that is not granted here.
"""

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"

TABLES = "accounts, transactions, entries, idempotency_keys"


def upgrade() -> None:
    op.execute("GRANT USAGE ON SCHEMA public TO ledger_app")
    op.execute("GRANT SELECT, INSERT ON transactions, entries, idempotency_keys TO ledger_app")
    op.execute("GRANT SELECT ON accounts TO ledger_app")
    # New accounts always start at balance 0 and are never system accounts: an INSERT
    # must not be a way to create money without a transfer.
    op.execute("GRANT INSERT (name, currency, allow_overdraft) ON accounts TO ledger_app")
    # The cached balance is the only column the app may ever change. A column-level
    # UPDATE grant is also what `SELECT ... FOR UPDATE` on accounts requires.
    op.execute("GRANT UPDATE (balance_cents) ON accounts TO ledger_app")
    # Expired idempotency keys are purged; nothing else is ever deleted.
    op.execute("GRANT DELETE ON idempotency_keys TO ledger_app")


def downgrade() -> None:
    op.execute(f"REVOKE ALL ON {TABLES} FROM ledger_app")
    op.execute("REVOKE USAGE ON SCHEMA public FROM ledger_app")
