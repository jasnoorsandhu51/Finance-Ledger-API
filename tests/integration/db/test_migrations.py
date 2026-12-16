from collections.abc import Iterator

import psycopg
import pytest
from alembic import command

from tests.pg import PgServer, alembic_config

SCRATCH_DB = "migrations_round_trip"


@pytest.fixture
def scratch_db(pg_server: PgServer) -> Iterator[str]:
    """An empty database owned by ledger_owner, separate from the shared session database."""
    with psycopg.connect(pg_server.conninfo("postgres"), autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {SCRATCH_DB} OWNER ledger_owner")
    yield SCRATCH_DB
    with psycopg.connect(pg_server.conninfo("postgres"), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE {SCRATCH_DB} WITH (FORCE)")


def _schema_objects(server: PgServer, dbname: str) -> tuple[set[str], set[str]]:
    with psycopg.connect(server.conninfo("ledger_owner", dbname)) as conn:
        tables = conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
        ).fetchall()
        functions = conn.execute(
            "SELECT proname FROM pg_proc WHERE pronamespace = 'public'::regnamespace"
        ).fetchall()
    return {t[0] for t in tables}, {f[0] for f in functions}


def test_upgrade_downgrade_upgrade(pg_server: PgServer, scratch_db: str) -> None:
    cfg = alembic_config(pg_server.sqlalchemy_url("ledger_owner", scratch_db))

    command.upgrade(cfg, "head")
    tables, functions = _schema_objects(pg_server, scratch_db)
    assert tables == {"alembic_version", "accounts", "transactions", "entries", "idempotency_keys"}
    assert functions == {
        "reject_mutation",
        "assert_transaction_balanced",
        "assert_transaction_has_entries",
    }

    command.downgrade(cfg, "base")
    assert _schema_objects(pg_server, scratch_db) == ({"alembic_version"}, set())

    command.upgrade(cfg, "head")
    assert len(_schema_objects(pg_server, scratch_db)[0]) == 5
