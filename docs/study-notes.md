# Study notes: decisions and why

A running log of the important decisions, in the order they were made. Each one
records **what** was chosen, **why**, what was **rejected**, and a one-line answer to
practise for interviews. The formal versions are the ADRs in [adr/](adr/).

---

## Phase 1: Foundations & CI

### 1. Sync endpoints, not async
- **What:** Endpoints are plain `def`. FastAPI runs them in a threadpool (40 threads by default).
- **Why:** A transfer is `BEGIN → lock rows → write → COMMIT`. Synchronous code shows that
  block as one straight line. With `async`, every `await` inside the transaction is a
  point where the event loop can run other work while row locks are held.
  Concurrency control comes from **Postgres row locks**, not from Python.
- **Rejected:** `async def` + an async driver. It buys more concurrent connections,
  but the DB connection pool is the real limit anyway.
- **Interview:** "Correctness comes from database locks, so I chose the model where the
  transaction boundary is most obvious. I'd switch to async only if a benchmark showed
  the threadpool was the bottleneck."

### 2. SQLAlchemy Core, not the ORM
- **What:** Explicit `select()` / `insert()` / `update()` statements. No sessions,
  no unit-of-work.
- **Why:** The ORM decides *when* SQL runs (autoflush, lazy loads). In a money path I
  want to see every statement and every `FOR UPDATE`.
- **Interview:** "In the write path, every lock is a line of code I can point to."

### 3. READ COMMITTED + `SELECT … FOR UPDATE`, not SERIALIZABLE
- **Why:** A transfer locks exactly the rows it changes. Under that lock nobody else can
  change them, so READ COMMITTED is safe. SERIALIZABLE would add
  serialization failures (SQLSTATE 40001) and a retry loop without catching anything extra.
- **When SERIALIZABLE is the right tool:** when a decision depends on rows you *can't*
  lock, e.g. "insert only if no row matching X exists" (write skew / phantoms).

### 4. Request ID middleware
- **What:** Each request gets an id. It comes from the incoming `X-Request-ID` header if
  that is safe, otherwise a new uuid4 is generated. The id is added to every log line of
  the request and echoed in the response header.
- **Why validate the incoming id?** It goes into logs. An attacker could send a huge
  value or one with quotes/newlines to forge log lines (**log injection**). The rule is
  1 to 128 characters of `[A-Za-z0-9._-]`, otherwise a fresh id is generated.
- **Why a raw ASGI middleware, not `BaseHTTPMiddleware`?** `BaseHTTPMiddleware` wraps the
  app in an extra task and buffers streaming responses. A plain ASGI class just wraps
  `send()` to read the status and add the header.
- **How does the id reach a sync endpoint running in another thread?** structlog stores
  it in a `contextvar`, and Starlette's `run_in_threadpool` **copies the context** into
  the worker thread.
- **Interview:** "With one id per request I can grep every log line a request produced,
  across layers."

### 5. All logs are JSON, one access line per request
- **What:** structlog formats *every* log record, including uvicorn's and libraries'.
  Uvicorn's own access log is silenced; the middleware writes `request.completed`
  with method, path, status, duration and request id.
- **Why:** Log tools (Fly, Datadog, Loki) parse JSON. Mixed plain text + JSON is hard to query.
- **Why log `path` and not the full URL:** query strings can contain secrets.

### 6. Config via pydantic-settings
- **What:** `LEDGER_*` env vars, validated at startup (`log_level` must be one of four values).
- **Why:** Fail fast on a bad config instead of at the first request. `frozen=True`
  so settings can't change while running.

### 7. Tooling versions come from one place
- **What:** The pre-commit hooks run `uv run ruff` / `uv run mypy`, the same versions
  pinned in `uv.lock` that CI uses.
- **Why:** The usual pre-commit setup pins its own copy of ruff/mypy, which drifts
  from the project's. Then "passes locally, fails in CI" happens.

### 8. Local Postgres on host port 5433
- **What:** Compose maps `127.0.0.1:5433 → 5432` inside the container.
- **Why:** A Homebrew Postgres was already on 5432 ("ports are not available").
  Binding to `127.0.0.1` (not `0.0.0.0`) keeps the dev DB off the network.

### Gotchas hit in Phase 1
- **Starlette deprecated plain `httpx` for `TestClient`.** It now wants `httpx2`. Fixed
  by switching the dependency, not by hiding the warning.
- **Testing log output via stdout was flaky.** The log handler stored the `sys.stdout`
  object at setup time, but pytest swaps `sys.stdout` between the setup and test
  phases. Fix: capture log *records* (`caplog`) and format them with the app's real
  formatter, which checks the same JSON without depending on streams.
- **CI failed in 5 s: `Unable to resolve action astral-sh/setup-uv@v10`.** That action
  publishes only exact tags (`v10.4.2`), no floating `v10`. Fix: pin every action to a
  **commit SHA** with the version as a comment. A tag can be moved to point at different
  code (a supply-chain attack vector); a SHA cannot. Dependabot can still bump SHAs.
- **The test client itself logs** (httpx logs "HTTP Request: GET …"). The test filters
  those out, since they are client output, not server output.

---

## Phase 2: Schema, migrations & DB-level invariants

### 9. Entries are the truth, the balance is a cache (ADR 0002)
- **What:** `entries` hold every money movement and are never changed. `accounts.balance_cents`
  is a copy kept up to date in the *same* DB transaction.
- **Why:** `SUM(entries)` is always right but gets slower as history grows. The overdraft check
  runs on every transfer while rows are locked, so it must be O(1).
- **How I know the cache is right:** same-transaction updates + `ledger reconcile` (Phase 9)
  recomputes it and exits 1 on drift.
- **Interview:** "Entries are the ledger; the balance is an index I maintain transactionally
  and audit with reconciliation."

### 10. Every invariant is enforced twice: in code and in Postgres
- **Why:** Code has bugs, and people run manual SQL. The DB is the last line of defence, so a
  bug becomes an error instead of corrupted money.
- **Which mechanism for which rule:**
  | Rule | DB mechanism |
  |---|---|
  | No illegal overdraft | `CHECK (allow_overdraft OR balance_cents >= 0)` |
  | Transaction sums to zero | deferred constraint trigger, checked at `COMMIT` |
  | At least two entries per transaction | deferred constraint trigger on `transactions` |
  | History is append-only | `BEFORE UPDATE OR DELETE` trigger **and** grants |
  | Amount never zero, currency `^[A-Z]{3}$`, only 2xx idempotency responses stored | `CHECK` |
  | A transaction is reversed at most once | `UNIQUE (reverses_id)` |
- **Interview:** "If the application had a bug, Postgres would reject the commit. I have
  tests that go around the app with raw SQL to prove it."

### 11. Why the sum-to-zero check is *deferred*
- **What:** `CREATE CONSTRAINT TRIGGER ... DEFERRABLE INITIALLY DEFERRED`.
- **Why:** A transfer inserts entries one at a time. After the first insert the transaction
  is unbalanced *on purpose*. A normal trigger would fire then and fail. A deferred one
  waits until `COMMIT`, when all entries are in.
- **Why a trigger and not a `CHECK`:** a `CHECK` sees only one row. "Sum over all rows of
  this transaction" needs a query, so it has to be a trigger.
- **Gotcha it avoids:** checking per *transaction*, not globally. Two unbalanced
  transactions that happen to cancel out still fail (there's a test).
- **Interview:** "A deferred constraint trigger lets the rule be temporarily false inside a
  transaction but never visible outside one."

### 12. Append-only: trigger **and** grants, each tested alone
- **Trigger:** `BEFORE UPDATE OR DELETE ... FOR EACH STATEMENT` raises. It stops even the
  table owner. Statement-level, so `DELETE FROM entries WHERE false` fails too: any
  *attempt* is an error, not just ones that hit rows.
- **Grants:** `ledger_app` has no UPDATE/DELETE on entries/transactions at all.
- **Tests prove each layer on its own:** as the *owner* (has every privilege), only the
  trigger can stop it. As the *app*, the privilege check fails before any trigger runs.
- **Gap to know about:** row/statement UPDATE/DELETE triggers don't fire on `TRUNCATE`. The
  app role has no TRUNCATE privilege (tested). The test suite uses TRUNCATE (as owner)
  precisely because it skips those triggers.
- **Interview:** "Defence in depth: even if someone grants the app too much, the trigger
  still blocks it, and vice versa."

### 13. Two DB roles: `ledger_owner` and `ledger_app`
- **What:** `ledger_owner` owns the database and all tables, and runs migrations. `ledger_app`
  is what the API connects as. It gets only what migration 0003 grants.
- **Why:** The table owner implicitly has every privilege, so if the API connected as the
  owner, grants would mean nothing. Least privilege limits the damage of a SQL-injection
  or app bug.
- **Grants that matter:**
  - `UPDATE (balance_cents)` only: a column-level grant. The app can't flip
    `allow_overdraft` or rename accounts. `SELECT ... FOR UPDATE` needs UPDATE on at least
    one column, so this grant also allows the row lock.
  - `INSERT (name, currency, allow_overdraft)` on accounts: **found while writing the grant
    tests.** A table-wide INSERT would let the app create an account *with a balance* (or
    a system account), creating money without a transfer and breaking "ledger sums to zero".
  - `DELETE` only on `idempotency_keys`, for purging.
- **Where roles are created:** `docker/initdb/01-roles.sh` (runs once when the Postgres
  volume is created). Roles are cluster-wide and have passwords, so they belong to
  provisioning, not to a schema migration. The same script bootstraps the test container.
- **Interview:** "The API's DB user physically cannot rewrite history or mint money; I
  test that it can still do the full transfer write path."

### 14. Hand-written migrations, raw SQL
- **What:** Alembic, but each migration is `op.execute("""SQL""")`. No autogenerate.
- **Why:** Autogenerate can't see triggers, constraint triggers or grants. Raw SQL reads the
  same as the data model, and Postgres DDL is transactional, so a failed migration rolls back
  completely.
- **Four small migrations:** tables → triggers → grants → seed. Each one is reviewable
  and has a working `downgrade()`. A test runs upgrade → downgrade → upgrade in a scratch DB.
- **Seed downgrade fails if the funding account has entries.** That's intended: you can't
  un-seed a ledger that has been used.

### 15. System funding account (one per currency)
- **What:** Seeded `System funding (USD)`, `is_system`, `allow_overdraft`. Money enters only by
  a transfer *from* it, so its balance is minus all money in circulation and the total of all
  balances is always 0.
- **DB rules:** `CHECK (NOT is_system OR allow_overdraft)` and a partial unique index
  `ON accounts (currency) WHERE is_system`, so there is exactly one per currency.

### 16. Test database: one container per session, TRUNCATE between tests
- **What:** testcontainers starts `postgres:16-alpine` once, mounts the same init script as
  compose, runs `alembic upgrade head` once, then before each DB test truncates all tables
  and re-inserts the rows the migrations seeded.
- **Why not "wrap each test in a transaction and roll back"?** Concurrency tests (Phase 7)
  need real commits that other connections can see. Rolled-back data is invisible to them.
- **Why re-insert seeds with `OVERRIDING SYSTEM VALUE`:** ids are `GENERATED ALWAYS`, so the
  override is needed to restore the original ids. Then `setval` makes new ids continue after them.
- **Random passwords per run** (`secrets.token_urlsafe`) so there are no hard-coded secrets.

### Gotchas hit in Phase 2
- **Readiness during init.** The Postgres image runs init scripts on a temporary server that
  listens only on the Unix socket. `pg_isready` over the socket says "ready" too early, so the
  compose healthcheck uses `-h 127.0.0.1` (TCP). testcontainers already checks over TCP.
- **Init scripts run only on an empty volume.** After changing them locally:
  `docker compose down -v && docker compose up -d db`.
- **Alembic's `fileConfig` would clobber the app's structlog setup** when tests run migrations
  in-process. `env.py` only loads the ini's logging config when run from the CLI
  (`config.cmd_opts is not None`).
- **Proving the tests can fail:** I broke each mechanism on purpose (moved the append-only
  trigger to INSERT, made the sum check non-deferred, widened the grants) and checked that
  tests went red each time (15, 9 and 3 failures).

---

## Practice questions so far
1. Why sync endpoints for a ledger? What would make you switch to async?
2. What problem does SERIALIZABLE solve that `FOR UPDATE` doesn't?
3. How does a request id reach log lines written from a threadpool thread?
4. Why not trust the client's `X-Request-ID` as-is?
5. Why is the sum-to-zero check a *deferred constraint trigger* and not a CHECK constraint?
6. The owner role has every privilege. What still stops it from deleting an entry?
7. Why can't the app role `INSERT` into `accounts.balance_cents`? What would break?
8. Why TRUNCATE between tests instead of rolling back a transaction?
9. Your balance is a cache. How do you know it is right?
