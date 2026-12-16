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
docker compose up -d db
uv run uvicorn ledger.main:app --reload
curl -i localhost:8000/healthz
```

## Development

```bash
uv run pytest                                      # tests
uv run ruff check . && uv run ruff format --check .
uv run mypy                                        # strict
uv run pre-commit install                          # run the above on every commit
```
