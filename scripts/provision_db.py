"""One-time production setup: create the roles and the database, store their URLs on Fly.

    export ADMIN_DATABASE_URL='postgresql://neondb_owner:...@ep-....neon.tech/neondb?sslmode=require'
    uv run python scripts/provision_db.py --app <fly-app>

ADMIN_DATABASE_URL is the provider's default owner role (on Neon, `neondb_owner`). It
needs CREATEROLE and CREATEDB, not superuser. This does what docker/initdb/01-roles.sh
does locally: `ledger_owner` owns the database and runs migrations, `ledger_app` is
what the API connects as. The generated passwords are never printed: they go straight
to `fly secrets import` on stdin. Refuses to run if either role already exists.
"""

import argparse
import os
import secrets
import subprocess
import sys
from urllib.parse import urlsplit, urlunsplit

import psycopg
from psycopg import sql

ROLES = ("ledger_owner", "ledger_app")
DBNAME = "ledger"


def provision(admin_url: str) -> dict[str, str]:
    """Create the roles and the database; return the Fly secrets (name -> URL)."""
    passwords = {role: secrets.token_urlsafe(32) for role in ROLES}
    # CREATE DATABASE cannot run inside a transaction block.
    with psycopg.connect(admin_url, autocommit=True) as conn:
        existing = conn.execute(
            "SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)", (list(ROLES),)
        ).fetchall()
        if existing:
            names = ", ".join(r[0] for r in existing)
            raise SystemExit(f"already provisioned (role {names} exists); nothing changed")
        for role, password in passwords.items():
            # Composed client-side: utility statements take no bind parameters.
            conn.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password)
                )
            )
        # Postgres 16: to create a database owned by another role you must be a member of it.
        conn.execute("GRANT ledger_owner TO current_user")
        conn.execute(
            sql.SQL("CREATE DATABASE {} OWNER ledger_owner").format(sql.Identifier(DBNAME))
        )
        print(f"created roles {', '.join(ROLES)} and database {DBNAME!r}")

    return {
        "LEDGER_OWNER_DATABASE_URL": _url(admin_url, "ledger_owner", passwords["ledger_owner"]),
        "LEDGER_DATABASE_URL": _url(admin_url, "ledger_app", passwords["ledger_app"]),
    }


def _url(admin_url: str, role: str, password: str) -> str:
    """The admin URL's host and options (e.g. sslmode=require), with another role and database."""
    parts = urlsplit(admin_url)
    host = parts.hostname or ""
    netloc = f"{role}:{password}@{host}" + (f":{parts.port}" if parts.port else "")
    return urlunsplit(("postgresql+psycopg", netloc, f"/{DBNAME}", parts.query, ""))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--app", required=True, help="Fly app to store the secrets on")
    args = parser.parse_args()
    admin_url = os.environ.get("ADMIN_DATABASE_URL")
    if not admin_url:
        parser.error("set ADMIN_DATABASE_URL")

    fly_secrets = provision(admin_url)
    stdin = "".join(f"{name}={value}\n" for name, value in fly_secrets.items())
    # --stage: stored now, applied by the next deploy (there may be no machines yet).
    subprocess.run(  # noqa: S603 - fixed command, our arguments
        ["fly", "secrets", "import", "--stage", "--app", args.app],  # noqa: S607 - flyctl on PATH
        input=stdin,
        text=True,
        check=True,
    )
    print(f"stored {', '.join(fly_secrets)} on Fly app {args.app}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
