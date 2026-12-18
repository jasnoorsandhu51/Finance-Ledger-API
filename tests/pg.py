"""Helpers for tests that talk to the real Postgres: where it is, and raw-SQL builders."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
from alembic.config import Config
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import TupleRow
from sqlalchemy.engine import URL

ROOT = Path(__file__).resolve().parents[1]
DBNAME = "ledger"

Conn = psycopg.Connection[TupleRow]


@dataclass(frozen=True)
class PgServer:
    """The test Postgres: its address and the password of each role on it."""

    host: str
    port: int
    passwords: Mapping[str, str]

    def conninfo(self, role: str, dbname: str = DBNAME) -> str:
        return make_conninfo(
            host=self.host,
            port=self.port,
            user=role,
            password=self.passwords[role],
            dbname=dbname,
        )

    def sqlalchemy_url(self, role: str, dbname: str = DBNAME) -> str:
        url = URL.create(
            "postgresql+psycopg",
            username=role,
            password=self.passwords[role],
            host=self.host,
            port=self.port,
            database=dbname,
        )
        return url.render_as_string(hide_password=False)


def alembic_config(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    # ConfigParser treats % as interpolation; escape it in case the URL is percent-encoded.
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


def reset_db(server: PgServer, seeded_accounts: Sequence[Mapping[str, Any]]) -> None:
    """Empty every table, then restore the accounts the migrations seeded (same ids)."""
    with psycopg.connect(server.conninfo("ledger_owner")) as conn:
        # TRUNCATE waits for every open transaction that has read these tables. Fail
        # loudly if a test left one open instead of hanging the whole suite.
        conn.execute("SET lock_timeout = '10s'")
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


def create_account(conn: Conn, *, currency: str = "USD", allow_overdraft: bool = False) -> int:
    row = conn.execute(
        "INSERT INTO accounts (name, currency, allow_overdraft) VALUES (%s, %s, %s) RETURNING id",
        ("test account", currency, allow_overdraft),
    ).fetchone()
    assert row is not None
    return int(row[0])


def insert_transaction(
    conn: Conn, *, kind: str = "transfer", reverses_id: UUID | None = None
) -> UUID:
    row = conn.execute(
        "INSERT INTO transactions (kind, reverses_id) VALUES (%s, %s) RETURNING id",
        (kind, reverses_id),
    ).fetchone()
    assert row is not None
    return UUID(str(row[0]))


def insert_entry(conn: Conn, transaction_id: UUID, account_id: int, amount_cents: int) -> None:
    conn.execute(
        "INSERT INTO entries (transaction_id, account_id, amount_cents) VALUES (%s, %s, %s)",
        (transaction_id, account_id, amount_cents),
    )


def post_transaction(conn: Conn, legs: Sequence[tuple[int, int]]) -> UUID:
    """Insert a transaction and its (account_id, amount_cents) entries. Balances are untouched."""
    tx_id = insert_transaction(conn)
    for account_id, amount_cents in legs:
        insert_entry(conn, tx_id, account_id, amount_cents)
    return tx_id


def count(conn: Conn, table: str) -> int:
    row = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))).fetchone()
    assert row is not None
    return int(row[0])


def snapshot(conn: Conn) -> dict[str, Any]:
    """Everything a transfer could write. Equal snapshots = the database is unchanged."""
    conn.rollback()  # end any earlier read transaction so we see the latest commits
    return {
        "transactions": count(conn, "transactions"),
        "entries": count(conn, "entries"),
        "idempotency_keys": count(conn, "idempotency_keys"),
        "balances": dict(conn.execute("SELECT id, balance_cents FROM accounts").fetchall()),
    }


def ledger_total(conn: Conn) -> int:
    conn.rollback()
    row = conn.execute("SELECT COALESCE(SUM(balance_cents), 0) FROM accounts").fetchone()
    assert row is not None
    return int(row[0])
