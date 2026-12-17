"""SQLAlchemy Core table definitions, for building queries.

The schema itself is owned by the hand-written migrations; these must mirror them.
tests/integration/db/test_tables.py fails if a column, type or nullability drifts.
Server-side defaults are deliberately not repeated here: an INSERT that omits a
column lets Postgres fill it in. A primary key filled in by Postgres is marked
FetchedValue(), so SQLAlchemy knows to expect it back rather than send it.
"""

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    FetchedValue,
    ForeignKey,
    Identity,
    Integer,
    MetaData,
    Table,
    Text,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB

metadata = MetaData()

accounts = Table(
    "accounts",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("name", Text, nullable=False),
    Column("currency", CHAR(3), nullable=False),
    Column("allow_overdraft", Boolean, nullable=False),
    Column("balance_cents", BigInteger, nullable=False),
    Column("is_system", Boolean, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

transactions = Table(
    "transactions",
    metadata,
    Column("id", Uuid, FetchedValue(), primary_key=True),  # DEFAULT gen_random_uuid()
    Column("kind", Text, nullable=False),
    Column("reverses_id", Uuid, ForeignKey("transactions.id"), nullable=True),
    Column("description", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

entries = Table(
    "entries",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("transaction_id", Uuid, ForeignKey("transactions.id"), nullable=False),
    Column("account_id", BigInteger, ForeignKey("accounts.id"), nullable=False),
    Column("amount_cents", BigInteger, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

idempotency_keys = Table(
    "idempotency_keys",
    metadata,
    Column("key", Text, primary_key=True),
    Column("request_hash", Text, nullable=False),
    Column("response_status", Integer, nullable=False),
    Column("response_body", JSONB, nullable=False),
    Column("transaction_id", Uuid, ForeignKey("transactions.id"), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
)
