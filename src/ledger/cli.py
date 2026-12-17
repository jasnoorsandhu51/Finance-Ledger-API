"""Operational commands: `uv run ledger --help`."""

import json
import re
from datetime import timedelta
from typing import Annotated

import typer
from sqlalchemy import delete, func

from ledger.config import Settings
from ledger.db import Database
from ledger.tables import idempotency_keys

app = typer.Typer(no_args_is_help=True, add_completion=False)

_DURATION_RE = re.compile(r"(\d+)([smhd])")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


@app.callback()
def main() -> None:
    """Ledger operations. Connects with LEDGER_DATABASE_URL (the ledger_app role)."""


def parse_duration(value: str) -> timedelta:
    """'90s', '30m', '24h', '7d' -> timedelta. Must be positive."""
    match = _DURATION_RE.fullmatch(value.strip())
    if not match or int(match[1]) == 0:
        raise typer.BadParameter("use a positive whole number with s, m, h or d, e.g. 24h")
    return timedelta(**{_UNITS[match[2]]: int(match[1])})


@app.command("purge-idempotency-keys")
def purge_idempotency_keys(
    older_than: Annotated[
        str, typer.Option("--older-than", help="Delete keys created longer ago than this.")
    ] = "24h",
) -> None:
    """Delete expired idempotency keys. A retry with a purged key is a new request."""
    age = parse_duration(older_than)
    db = Database.from_settings(Settings())
    try:
        with db.transaction() as conn:
            deleted = conn.execute(
                delete(idempotency_keys).where(idempotency_keys.c.created_at < func.now() - age)
            ).rowcount
    finally:
        db.engine.dispose()
    typer.echo(json.dumps({"deleted": deleted, "older_than": older_than}))
