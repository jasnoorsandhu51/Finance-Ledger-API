# Ledger API

[![CI](https://github.com/jasnoorsandhu51/Finance-Ledger-API/actions/workflows/ci.yml/badge.svg)](https://github.com/jasnoorsandhu51/Finance-Ledger-API/actions/workflows/ci.yml)

A double-entry ledger REST API: every transfer writes balanced debit and credit
entries, money never appears or disappears, and retried requests never charge twice.
Correctness is enforced in application code **and** in PostgreSQL, and proven by tests.

> 🚧 Work in progress. See [docs/adr](docs/adr) for design decisions.

## Quick start

Requires [uv](https://docs.astral.sh/uv/) and Docker.

```bash
cp .env.example .env
uv sync
docker compose up -d --wait db      # Postgres 16; first start creates the DB roles
uv run alembic upgrade head          # schema, triggers, grants, seed
uv run uvicorn ledger.main:app --reload
curl -i localhost:8000/healthz
```

## Development

```bash
uv run pytest                                      # tests (Docker needed: real Postgres)
uv run ruff check . && uv run ruff format --check .
uv run mypy                                        # strict
uv run pre-commit install                          # run the above on every commit
```

## Database

Two roles: `ledger_owner` owns the tables and runs migrations; `ledger_app` (used by
the API) can insert and read, and update only `accounts.balance_cents`. Postgres
itself rejects unbalanced transactions (checked at commit), edits or deletes of
ledger history, and overdrafts on accounts that do not allow them. See
[ADR 0002](docs/adr/0002-cached-balance-and-db-invariants.md).
