# Ledger API

[![CI](https://github.com/jasnoorsandhu51/Finance-Ledger-API/actions/workflows/ci.yml/badge.svg)](https://github.com/jasnoorsandhu51/Finance-Ledger-API/actions/workflows/ci.yml)

A double-entry ledger REST API in Python (FastAPI) and PostgreSQL. Every transfer
writes balanced debit and credit entries, money never appears or disappears, retried
requests never charge twice, and concurrent transfers never deadlock. Each rule is
enforced twice, in application code **and** by Postgres constraints, triggers and
grants. Each is proven by tests: a 1,000-transfer concurrency storm over real HTTP,
Hypothesis state-machine tests, and a reconciliation command that recomputes every
balance from the entries.

**Live:** <https://finance-ledger-api.fly.dev/docs> (interactive API docs). It sleeps
when idle, so the first request can take a few seconds.

## Try it in 5 minutes

Requires Docker. No `.env` needed.

```bash
git clone https://github.com/jasnoorsandhu51/Finance-Ledger-API.git && cd Finance-Ledger-API
docker compose up --build --wait     # Postgres, then migrations, then the API on :8000
```

Create two accounts, fund Alice from the system account (id 1, the only way money
enters the ledger), and pay Bob:

```bash
H='Content-Type: application/json'
curl -s -X POST localhost:8000/accounts -H "$H" -d '{"name": "Alice", "currency": "USD"}'   # id 2
curl -s -X POST localhost:8000/accounts -H "$H" -d '{"name": "Bob", "currency": "USD"}'     # id 3
curl -s -X POST localhost:8000/transfers -H "$H" -H 'Idempotency-Key: fund-alice-1' \
  -d '{"from_account_id": 1, "to_account_id": 2, "amount_cents": 10000}'
curl -s -i -X POST localhost:8000/transfers -H "$H" -H 'Idempotency-Key: rent-2026-12' \
  -d '{"from_account_id": 2, "to_account_id": 3, "amount_cents": 2500}'
# HTTP/1.1 201 Created
# location: /transactions/e5cf5e40-…
```

The client timed out and isn't sure it worked? Send the **same request again**. It is
a replay: same response, `Idempotent-Replayed: true`, and no money moves twice.

```bash
curl -s -i -X POST localhost:8000/transfers -H "$H" -H 'Idempotency-Key: rent-2026-12' \
  -d '{"from_account_id": 2, "to_account_id": 3, "amount_cents": 2500}' | grep -i replayed
# idempotent-replayed: true
curl -s localhost:8000/accounts/2/balance   # {"account_id":2,"currency":"USD","balance_cents":7500}
```

Overspending is refused with an RFC 9457 problem, and the books still balance:

```bash
curl -s -X POST localhost:8000/transfers -H "$H" -H 'Idempotency-Key: too-much' \
  -d '{"from_account_id": 3, "to_account_id": 2, "amount_cents": 999999}'
# {"type":"…/docs/problems.md#insufficient-funds","title":"Insufficient funds","status":422,…}
docker compose run --rm --no-deps api ledger reconcile    # JSON report, "ok": true, exit 0
```

Interactive API docs: <http://localhost:8000/docs>. Stop with `docker compose down`
(add `-v` to delete the data).

## Architecture

```mermaid
flowchart LR
    client["Client"] -->|"HTTPS + Idempotency-Key"| routers
    subgraph app["API process: FastAPI, sync endpoints, N uvicorn workers"]
        routers["Routers (api/)"] --> services["Services: transfers, reversals,<br/>idempotency, locking"]
        services --> posting["posting.write_transaction:<br/>the only code that writes entries"]
    end
    posting -->|"SQLAlchemy Core, READ COMMITTED<br/>+ SELECT ... FOR UPDATE, role ledger_app"| pg[("PostgreSQL 16<br/>CHECKs, triggers, grants")]
    cli["ledger reconcile"] -->|"read-only REPEATABLE READ snapshot"| pg
    migrate["alembic, role ledger_owner"] -->|"schema, triggers, grants"| pg
```

A transfer is one database transaction:

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant P as Postgres
    C->>A: POST /transfers (Idempotency-Key: k)
    A->>P: BEGIN, SET LOCAL lock_timeout / statement_timeout
    A->>P: pg_try_advisory_xact_lock(hash(k))
    alt another request holds k
        A-->>C: ROLLBACK, 409 idempotency-key-in-use
    end
    A->>P: SELECT FROM idempotency_keys WHERE key = k
    alt seen with the same body
        A-->>C: ROLLBACK, saved 201 + Idempotent-Replayed: true
    else seen with a different body
        A-->>C: ROLLBACK, 422 idempotency-key-reused
    end
    A->>P: SELECT FROM accounts WHERE id IN (a, b) ORDER BY id FOR UPDATE
    Note over A: both exist, different, same currency, enough funds
    A->>P: INSERT transaction + 2 entries, UPDATE 2 balances
    A->>P: INSERT idempotency_keys (k, hash, response)
    A->>P: COMMIT (deferred trigger: entries sum to 0)
    A-->>C: 201 + Location
```

## How correctness is guaranteed

| Invariant | In code | In Postgres | Proven by |
|---|---|---|---|
| Money is integer cents | Pydantic `StrictInt`, 1 to 10¹² (`100.0`, `"100"`, `true` rejected) | `BIGINT` columns, `CHECK (amount_cents <> 0)` | `tests/unit/test_schemas.py` |
| Every transaction sums to 0 | `posting.write_transaction` writes negated pairs | deferred constraint trigger at `COMMIT`, plus ≥ 2 entries | `test_unbalanced_transaction_fails_at_commit_not_at_insert`, `ledger reconcile` |
| No overdraft unless allowed | funds check *after* `FOR UPDATE` | `CHECK (allow_overdraft OR balance_cents >= 0)` | `test_database_rejects_an_overdraft_the_code_missed`, storm test |
| History is append-only | no UPDATE/DELETE path; corrections are reversals | `BEFORE UPDATE OR DELETE` trigger, and no such grant for `ledger_app` | `test_history_cannot_be_rewritten`, `test_app_role_is_denied` |
| The ledger sums to 0 | money enters only from the system account | `ledger_app` can't INSERT a balance (column-level grant) | `test_ledger_always_sums_to_zero`, storm, state machine |
| Exactly-once transfers | idempotency key row written in the same transaction as the entries | advisory lock per key, `PRIMARY KEY` on the key as a backstop | `test_five_retries_move_money_once`, `test_crash_before_the_key_is_saved_leaves_nothing`, 20 copies at once |
| No deadlocks | `lock_accounts`: one `FOR UPDATE … ORDER BY id` | row locks taken in ascending id order | 600 opposite-direction transfers; a negative control proves the wrong order does deadlock |
| Cached balance = `SUM(entries)` | updated in the same transaction, under the row lock | only `UPDATE (balance_cents)` is granted | `ledger reconcile` (a corrupted balance → exit 1, naming the account); checked after every state-machine step |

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

## Benchmark

[k6](https://k6.io/) (`bench/transfers.js`), 60 s per run, 50 concurrent clients sending
random transfers with fresh idempotency keys. API, Postgres and k6 all run in Docker
on one Apple M2 laptop (8 GB RAM; Docker VM with 8 CPUs and 4 GB):

| Scenario | Transfers/s | p50 | p95 | p99 | Errors |
|---|---:|---:|---:|---:|---:|
| 100 accounts, 2 workers | 644 | 72 ms | 132 ms | 170 ms | 0 |
| 100 accounts, 4 workers | 897 | 57 ms | 110 ms | 146 ms | 0 |
| 2 accounts (one hot pair), 2 workers | 444 | 52 ms | 413 ms | 1.37 s | 0 |

Throughput rises with uvicorn workers, so the limit here is Python CPU, not Postgres.
With one hot pair every transfer waits for the same two row locks: they run one at a
time, and the tail latency is the queue. No request hit the 5 s lock timeout.
`ledger reconcile` was clean afterwards (72,064 transactions after the first two runs).

```bash
docker compose --profile bench run --rm k6                      # 100 accounts
BENCH_ACCOUNTS=2 docker compose --profile bench run --rm k6     # hot pair
WEB_CONCURRENCY=4 docker compose up -d --wait api               # more workers
```

## Development

Requires [uv](https://docs.astral.sh/uv/) and Docker.

```bash
cp .env.example .env
uv sync
docker compose up -d --wait db                     # only Postgres, on 127.0.0.1:5433
uv run alembic upgrade head                        # schema, triggers, grants, seed
uv run uvicorn ledger.main:create_app --factory --reload
uv run pytest                                      # all tests; coverage must stay >= 90 %
uv run pytest -m "not slow"                        # skip the concurrency and property suites
uv run ruff check . && uv run ruff format --check .
uv run mypy                                        # strict
uv run pre-commit install                          # run the above on every commit
uv run ledger reconcile                                 # check balances against entries; exit 1 on mismatch
uv run ledger purge-idempotency-keys --older-than 24h   # delete expired idempotency keys
```

CI runs lint, types and the full test suite (coverage 99 %), then builds the image and
smoke-tests the whole `docker compose` stack. On `main` it deploys to Fly.io and
smoke-tests the live app ([docs/deploy.md](docs/deploy.md)).

## Database

Two roles: `ledger_owner` owns the tables and runs migrations; `ledger_app` (used by
the API) can insert and read, and update only `accounts.balance_cents`. Postgres
itself rejects unbalanced transactions (checked at commit), edits or deletes of
ledger history, and overdrafts on accounts that do not allow them. See
[ADR 0002](docs/adr/0002-cached-balance-and-db-invariants.md).

## Design decisions

- [ADR 0001](docs/adr/0001-stack-choices.md): sync FastAPI, SQLAlchemy Core, READ COMMITTED + `FOR UPDATE`
- [ADR 0002](docs/adr/0002-cached-balance-and-db-invariants.md): entries are the truth, the balance is a cache; invariants in Postgres
- [ADR 0003](docs/adr/0003-idempotency.md): idempotency keys, advisory locks, what is stored
- [ADR 0004](docs/adr/0004-reversals.md): corrections as reversal transactions
- [ADR 0005](docs/adr/0005-deployment.md): container, Fly.io + Neon, continuous deployment

## What I'd do next

- **Authentication** (API keys), with idempotency keys scoped per client, and rate limits.
- **Multi-currency**: FX transfers as four entries through per-currency clearing accounts.
- **Outbox table** written in the same transaction as the entries, so other services
  get "transfer committed" events exactly once.
- **Hot accounts**: split a busy account into sub-accounts, or batch its postings, so
  one row lock is not the bottleneck (see the hot-pair benchmark).
- **Scale reads**: partition `entries` by time, serve history from a read replica, and
  run reconciliation on the replica.
