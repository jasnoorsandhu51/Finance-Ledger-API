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
| `POST /transfers` (header `Idempotency-Key` required) | 201 + `Location` | 400 missing/invalid key · 404 account · 409 same key in flight · 422 insufficient funds / same account / currency mismatch / key reused with a different body / validation |
| `GET /accounts/{id}/entries?limit=&cursor=` | 200 `{items, next_cursor}`, newest first, with `balance_after_cents` | 400 bad cursor · 404 · 422 |
| `GET /transactions/{id}` | 200 (with its entries) | 404 · 422 |
| `POST /transactions/{id}/reversals` (header `Idempotency-Key` required) | 201 + `Location` | 400 missing/invalid key · 404 · 409 already reversed / same key in flight · 422 would overdraw / reversal of a reversal / key reused |
| `GET /healthz` | 200 (process is up; no database check) | |
| `GET /readyz` | 200 (database answers) | 503 `database-unavailable` |

Any endpoint answers 503 `lock-timeout` with `Retry-After: 1` if an account it needs
stays locked past the lock timeout; nothing was written, so the same request can be retried.

```bash
curl -s -X POST localhost:8000/accounts \
  -H 'content-type: application/json' -d '{"name": "Alice", "currency": "USD"}'
# {"id":2,"name":"Alice","currency":"USD","allow_overdraft":false,"is_system":false,
#  "balance_cents":0,"created_at":"..."}
```

Money enters the ledger only by a transfer from the system funding account (id 1,
which is allowed to go negative), so all balances always sum to 0:

```bash
curl -s -X POST localhost:8000/transfers -H 'content-type: application/json' \
  -H 'Idempotency-Key: fund-alice-1' \
  -d '{"from_account_id": 1, "to_account_id": 2, "amount_cents": 10000}'
curl -s -X POST localhost:8000/transfers -H 'content-type: application/json' \
  -H 'Idempotency-Key: rent-dec' \
  -d '{"from_account_id": 2, "to_account_id": 3, "amount_cents": 2500, "description": "rent"}'
# {"id":"17c3…","kind":"transfer","entries":[{"account_id":2,"amount_cents":-2500,…},
#                                           {"account_id":3,"amount_cents":2500,…}],…}
```

A transfer locks both accounts (`SELECT … FOR UPDATE`, always in ascending id order,
so two opposite transfers cannot deadlock), checks them, and writes one transaction,
two entries and both balances in a single database transaction.

**Retries are safe.** Every transfer carries an `Idempotency-Key`. Sending the same
key and body again returns the original response byte for byte, with
`Idempotent-Replayed: true`, and moves no money. The same key with a different body is
a 422. The key is recorded in the same database transaction as the entries, so a
crash can never leave one without the other. Rejected transfers don't use up the key.
See [ADR 0003](docs/adr/0003-idempotency.md).

**Mistakes are reversed, never edited.** History is append-only, so a wrong transfer
is undone by a reversal: a new transaction with every entry negated, linked to the
original by `reverses_id`. A transaction can be reversed once, and a reversal that
would overdraw an account is rejected. See [ADR 0004](docs/adr/0004-reversals.md).

```bash
curl -s -X POST localhost:8000/transactions/17c3…/reversals \
  -H 'Idempotency-Key: undo-rent-dec' -H 'content-type: application/json' \
  -d '{"description": "charged twice"}'
```

**History pages are stable.** `GET /accounts/{id}/entries` uses keyset pagination
(`WHERE id < cursor ORDER BY id DESC`, no OFFSET): new entries arriving while a
client pages never cause skips or duplicates. Each entry carries the account's
balance right after it.

Money is always integer cents. New accounts start at 0: a body that tries to set
`balance_cents` or `is_system` is rejected. Every error is `application/problem+json`
([RFC 9457](https://www.rfc-editor.org/rfc/rfc9457)); the types are listed in
[docs/problems.md](docs/problems.md).

## Concurrency proof

`tests/concurrency` starts a real `uvicorn` server (two worker processes, so no lock
can hide in Python memory) and attacks it over HTTP:

- **Storm:** 1,000 random transfers between 10 accounts from 50 concurrent clients.
  Every response is a 201 or a clean 422 `insufficient-funds`, never a 500. Every
  balance equals the sum of the successful responses, no account that may not overdraw
  is negative, every cached balance equals the sum of its entries, and the ledger
  still sums to 0. It passed 10 runs in a row, each with a different random seed.
- **Opposite directions:** 300 A→B and 300 B→A transfers interleaved: 600 × 201, no deadlocks.
- **Negative control:** two raw-SQL transactions that lock in the *wrong* order do
  deadlock (`DeadlockDetected`). This shows the scenario is real and that the tests would see it.
- **Races:** the same `Idempotency-Key` sent 20 times at once moves money once. 20
  reversals of one transfer with different keys produce exactly one reversal.

| Run | Result |
|---|---|
| 1,000 transfers, 50 clients (×10 runs) | 0 errors; 276–494 req/s; p95 286–641 ms |
| 10,000 transfers, 100 clients | 9,570 committed, 430 insufficient funds, 0 errors; 510 req/s; p50 164 ms, p95 434 ms |

Measured on an Apple M2 laptop (8 GB) with Postgres 16 in Docker and the load generator
on the same machine. These are correctness runs, not a tuned benchmark.

```bash
uv run pytest tests/concurrency -s                      # prints the storm summary
LEDGER_STORM_N=10000 LEDGER_STORM_CONCURRENCY=100 uv run pytest tests/concurrency/test_storm.py -s
LEDGER_STORM_SEED=<seed> uv run pytest tests/concurrency/test_storm.py   # replay a failure
```

## Reconciliation

`accounts.balance_cents` is a cache; the entries are the truth. `ledger reconcile`
recomputes everything from the entries and prints a JSON report:

```bash
$ uv run ledger reconcile
{
  "checked": {
    "accounts": 5,
    "transactions": 3,
    "entries": 6
  },
  "ledger_total_cents": 0,
  "balance_mismatches": [],
  "unbalanced_transactions": [],
  "ok": true
}
```

It checks that each cached balance equals the sum of that account's entries, that each
transaction's entries sum to 0 (and that there are at least two), and that all balances
together sum to 0. It exits 1 if any check fails and names the account (with the
difference) or the transaction. All checks run in one read-only `REPEATABLE READ`
snapshot, so it gives a consistent answer while transfers keep committing. The storm
test ends by running this command; a test that corrupts one balance as the owner role
checks that the report names exactly that account and the size of the difference.

## Logs

One JSON line per event. Each request logs `request.completed` (method, path, status,
`duration_ms`); each transfer or reversal logs `transfer.committed`, `.replayed` or
`.rejected`, with the reason and the idempotency outcome (`new`, `replayed`,
`conflict` or `mismatch`). Every line carries the request's `request_id`, which is also
returned in the `X-Request-ID` header, so one request can be followed from start to end:

```bash
uv run uvicorn ledger.main:create_app --factory | jq -c 'select(.request_id == "<id>")'
```

## Property-based tests

`tests/property` uses [Hypothesis](https://hypothesis.readthedocs.io/) to generate random
*sequences* of API calls: create accounts, fund them, transfer (including exactly the
balance and one cent more), retry a request, reuse a key with a different body, reverse
a transaction, and send requests that name unknown accounts or transactions. Every
response is checked against a small in-memory model of the ledger. After every step:

- every balance, and the number of transactions, entries and idempotency keys, match the model;
- every cached balance equals the sum of its entries, every transaction sums to 0, and
  the ledger sums to 0;
- no account that may not overdraw is negative;
- a retried request gets a byte-identical replay, and a failed request leaves no key behind.

On a failure Hypothesis shrinks the run to the shortest failing sequence. It found one
real bug: an account name with a control character (`"0\x1f"`) was accepted and stored
as-is, invisible next to `"0"`, because Python and Pydantic disagree on whether
`\x1f` is whitespace. Names now reject control characters. To check that the suite
catches bugs, eight bugs were injected into the app one at a time (an off-by-one in the
funds check, replays that ignore the body, an unsorted canonical JSON, and others). All
eight are caught.

```bash
uv run pytest tests/property -s                         # prints how often each outcome was hit
HYPOTHESIS_PROFILE=thorough uv run pytest tests/property   # 1,000 runs instead of 60
```

The `thorough` profile passed on an Apple M2 laptop: 1,000 runs, about 38,000 API calls,
every outcome reached, in 6.5 minutes.

## Development

```bash
uv run pytest                                      # tests (Docker needed: real Postgres)
uv run pytest -m "not slow"                        # skip the concurrency and property suites
uv run ruff check . && uv run ruff format --check .
uv run mypy                                        # strict
uv run pre-commit install                          # run the above on every commit
uv run ledger reconcile                                 # check balances against entries; exit 1 on mismatch
uv run ledger purge-idempotency-keys --older-than 24h   # delete expired idempotency keys
```

## Database

Two roles: `ledger_owner` owns the tables and runs migrations; `ledger_app` (used by
the API) can insert and read, and update only `accounts.balance_cents`. Postgres
itself rejects unbalanced transactions (checked at commit), edits or deletes of
ledger history, and overdrafts on accounts that do not allow them. See
[ADR 0002](docs/adr/0002-cached-balance-and-db-invariants.md).
