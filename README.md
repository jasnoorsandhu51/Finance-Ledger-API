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
uv run uvicorn ledger.main:create_app --factory --reload
curl -i localhost:8000/healthz
```

Interactive API docs: <http://localhost:8000/docs>.

## API

| Method & path | Success | Errors |
|---|---|---|
| `POST /accounts` | 201 + `Location` | 422 |
| `GET /accounts/{id}` | 200 (includes `balance_cents`) | 404 · 422 |
| `GET /accounts/{id}/balance` | 200 | 404 · 422 |
| `GET /healthz` | 200 | |

```bash
curl -s -X POST localhost:8000/accounts \
  -H 'content-type: application/json' -d '{"name": "Alice", "currency": "USD"}'
# {"id":2,"name":"Alice","currency":"USD","allow_overdraft":false,"is_system":false,
#  "balance_cents":0,"created_at":"..."}
```

Money is always integer cents. New accounts start at 0: a body that tries to set
`balance_cents` or `is_system` is rejected. Every error is `application/problem+json`
([RFC 9457](https://www.rfc-editor.org/rfc/rfc9457)); the types are listed in
[docs/problems.md](docs/problems.md).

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
