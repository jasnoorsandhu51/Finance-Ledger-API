"""Create accounts, transactions, entries and idempotency_keys.

Revision ID: 0001
Revises:
"""

from alembic import op

revision: str = "0001"
down_revision: str | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE accounts (
            id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            name            TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
            currency        CHAR(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
            allow_overdraft BOOLEAN NOT NULL DEFAULT false,
            balance_cents   BIGINT NOT NULL DEFAULT 0,
            is_system       BOOLEAN NOT NULL DEFAULT false,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT accounts_no_overdraft CHECK (allow_overdraft OR balance_cents >= 0),
            CONSTRAINT accounts_system_may_overdraft CHECK (NOT is_system OR allow_overdraft)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX accounts_one_system_account_per_currency
            ON accounts (currency) WHERE is_system
    """)

    op.execute("""
        CREATE TABLE transactions (
            id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            kind        TEXT NOT NULL CHECK (kind IN ('transfer', 'reversal')),
            reverses_id UUID UNIQUE REFERENCES transactions (id),
            description TEXT,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT transactions_reversal_has_target
                CHECK ((kind = 'reversal') = (reverses_id IS NOT NULL))
        )
    """)

    op.execute("""
        CREATE TABLE entries (
            id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            transaction_id UUID NOT NULL REFERENCES transactions (id),
            account_id     BIGINT NOT NULL REFERENCES accounts (id),
            amount_cents   BIGINT NOT NULL CHECK (amount_cents <> 0),
            created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX entries_account_id_id_idx ON entries (account_id, id DESC)")
    op.execute("CREATE INDEX entries_transaction_id_idx ON entries (transaction_id)")

    op.execute("""
        CREATE TABLE idempotency_keys (
            key             TEXT PRIMARY KEY CHECK (length(key) BETWEEN 1 AND 255),
            request_hash    TEXT NOT NULL CHECK (request_hash ~ '^[0-9a-f]{64}$'),
            response_status INT NOT NULL CHECK (response_status BETWEEN 200 AND 299),
            response_body   JSONB NOT NULL,
            transaction_id  UUID REFERENCES transactions (id),
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    op.execute("CREATE INDEX idempotency_keys_created_at_idx ON idempotency_keys (created_at)")


def downgrade() -> None:
    op.execute("DROP TABLE idempotency_keys, entries, transactions, accounts")
