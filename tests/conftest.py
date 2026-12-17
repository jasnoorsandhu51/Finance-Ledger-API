import secrets
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from alembic import command
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.rows import dict_row
from pydantic import SecretStr
from testcontainers.community.postgres import PostgresContainer

from ledger.config import Settings
from ledger.db import Database
from ledger.main import create_app
from tests.pg import DBNAME, ROOT, Conn, PgServer, alembic_config


@pytest.fixture
def settings(clean_db: PgServer) -> Settings:
    # Explicit values, and no .env file, so a developer's local config cannot leak in.
    return Settings(
        _env_file=None,
        database_url=SecretStr(clean_db.sqlalchemy_url("ledger_app")),
        log_level="INFO",
        log_json=True,
    )


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as c:
        yield c


@pytest.fixture
def db(settings: Settings) -> Iterator[Database]:
    """The API's own Database object (connects as ledger_app), outside any HTTP request."""
    database = Database.from_settings(settings)
    try:
        yield database
    finally:
        database.engine.dispose()


# ---------------------------------------------------------------- Postgres


@pytest.fixture(scope="session")
def pg_server() -> Iterator[PgServer]:
    """One real Postgres per test session, bootstrapped by the same script as docker compose."""
    passwords = {r: secrets.token_urlsafe(16) for r in ("postgres", "ledger_owner", "ledger_app")}
    container = (
        PostgresContainer(
            "postgres:16-alpine",
            username="postgres",
            password=passwords["postgres"],
            dbname=DBNAME,
            driver="psycopg",
        )
        .with_env("LEDGER_OWNER_PASSWORD", passwords["ledger_owner"])
        .with_env("LEDGER_APP_PASSWORD", passwords["ledger_app"])
        .with_volume_mapping(ROOT / "docker" / "initdb", "/docker-entrypoint-initdb.d")
    )
    with container:
        yield PgServer(
            host=container.get_container_host_ip(),
            port=int(container.get_exposed_port(5432)),
            passwords=passwords,
        )


@pytest.fixture(scope="session")
def seeded_accounts(pg_server: PgServer) -> list[dict[str, Any]]:
    """Migrate once per session; return the account rows the migrations seeded."""
    command.upgrade(alembic_config(pg_server.sqlalchemy_url("ledger_owner")), "head")
    with psycopg.connect(pg_server.conninfo("ledger_owner"), row_factory=dict_row) as conn:
        return conn.execute("SELECT * FROM accounts ORDER BY id").fetchall()


@pytest.fixture
def clean_db(pg_server: PgServer, seeded_accounts: list[dict[str, Any]]) -> PgServer:
    """Put the database back to its just-migrated state before the test.

    TRUNCATE rather than a rolled-back outer transaction: concurrency tests need real
    commits that other connections can see. TRUNCATE does not fire the append-only
    UPDATE/DELETE triggers, and only the owner role is allowed to run it.
    """
    with psycopg.connect(pg_server.conninfo("ledger_owner")) as conn:
        conn.execute("TRUNCATE accounts, transactions, entries, idempotency_keys RESTART IDENTITY")
        for row in seeded_accounts:
            conn.execute(
                sql.SQL("INSERT INTO accounts ({}) OVERRIDING SYSTEM VALUE VALUES ({})").format(
                    sql.SQL(", ").join(map(sql.Identifier, row)),
                    sql.SQL(", ").join(map(sql.Placeholder, row)),
                ),
                row,
            )
        # Restored rows kept their ids; new accounts are numbered after them.
        conn.execute(
            "SELECT setval(pg_get_serial_sequence('accounts', 'id'), max(id)) FROM accounts"
        )
    return pg_server


def _connect(server: PgServer, role: str) -> Iterator[Conn]:
    conn = psycopg.connect(server.conninfo(role))
    try:
        yield conn
    finally:
        conn.close()  # discards any open transaction


@pytest.fixture
def owner_conn(clean_db: PgServer) -> Iterator[Conn]:
    """Connection as the table owner: every privilege, so only triggers/constraints stop it."""
    yield from _connect(clean_db, "ledger_owner")


@pytest.fixture
def app_conn(clean_db: PgServer) -> Iterator[Conn]:
    """Connection as the role the API uses: limited to what migrations granted."""
    yield from _connect(clean_db, "ledger_app")
