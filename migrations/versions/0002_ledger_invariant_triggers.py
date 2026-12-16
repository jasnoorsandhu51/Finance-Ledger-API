"""Append-only history and balanced transactions, enforced by triggers.

Revision ID: 0002
Revises: 0001
"""

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"


def upgrade() -> None:
    # Append-only: any UPDATE or DELETE statement on entries/transactions is rejected,
    # whoever runs it (the owner role included). Statement-level, so even a statement
    # that matches zero rows fails loudly. TRUNCATE is not covered by these triggers;
    # the app role simply has no TRUNCATE privilege.
    op.execute("""
        CREATE FUNCTION reject_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP
                USING HINT = 'Correct a transaction by posting a reversal.';
        END;
        $$
    """)
    for table in ("entries", "transactions"):
        op.execute(f"""
            CREATE TRIGGER {table}_append_only
                BEFORE UPDATE OR DELETE ON {table}
                FOR EACH STATEMENT EXECUTE FUNCTION reject_mutation()
        """)

    # Balanced: at COMMIT, the entries of every transaction touched must sum to zero.
    # DEFERRABLE INITIALLY DEFERRED means the check waits until all entries are inserted.
    op.execute("""
        CREATE FUNCTION assert_transaction_balanced() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            total NUMERIC;
        BEGIN
            SELECT SUM(amount_cents) INTO total
              FROM entries WHERE transaction_id = NEW.transaction_id;
            IF total <> 0 THEN
                RAISE EXCEPTION 'transaction % is unbalanced: entries sum to %',
                    NEW.transaction_id, total
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER entries_balanced
            AFTER INSERT ON entries
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION assert_transaction_balanced()
    """)

    # An empty transaction would "sum to zero" too; require real double entries.
    op.execute("""
        CREATE FUNCTION assert_transaction_has_entries() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF (SELECT count(*) FROM entries WHERE transaction_id = NEW.id) < 2 THEN
                RAISE EXCEPTION 'transaction % has fewer than two entries', NEW.id
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END;
        $$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER transactions_have_entries
            AFTER INSERT ON transactions
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION assert_transaction_has_entries()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER transactions_have_entries ON transactions")
    op.execute("DROP FUNCTION assert_transaction_has_entries()")
    op.execute("DROP TRIGGER entries_balanced ON entries")
    op.execute("DROP FUNCTION assert_transaction_balanced()")
    for table in ("entries", "transactions"):
        op.execute(f"DROP TRIGGER {table}_append_only ON {table}")
    op.execute("DROP FUNCTION reject_mutation()")
