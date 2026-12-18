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

## Phase 3: Accounts API & error model

### 17. One way to run a transaction: `db.transaction()`
- **What:** `with db.transaction() as conn:` runs `BEGIN`, sets `lock_timeout` (5 s) and
  `statement_timeout` (10 s) **for this transaction only**, then commits, or rolls back if
  the block raises. Every endpoint uses it, reads included.
- **Why `SET LOCAL` and not `SET`:** connections are pooled. A plain `SET` sticks to the
  connection and leaks into whatever request borrows it next. `SET LOCAL` ends with the
  transaction. It is also the only form that is safe behind PgBouncer in transaction mode.
- **How:** `SELECT set_config('lock_timeout', :v, true)`. The `true` means "local".
  Unlike `SET LOCAL`, `set_config` accepts bind parameters, so no string formatting in SQL.
- **Why timeouts at all:** without `lock_timeout`, a request waiting on a locked row waits
  forever and threads pile up behind a hot account. A bounded wait fails fast and can be
  retried (Phase 9 maps it to 503 + `Retry-After`).
- **Isolation set on the engine:** `READ COMMITTED` explicitly, so ADR 0001 is in code,
  not just a Postgres default.
- **Interview:** "Timeouts are per transaction with SET LOCAL, because pooled connections
  are shared, and a session setting would leak into the next request."

### 18. Commit *before* the response, so no yield dependency
- **What:** The endpoint opens the transaction itself (`with db.transaction()`), instead
  of a FastAPI `Depends` that yields a connection and commits afterwards.
- **Why:** The commit is where the deferred sum-to-zero trigger runs, so it can fail. A
  yield dependency's cleanup may run after the response is already sent
  (FastAPI has changed this timing between versions). Then the client
  could get a 201 for a transaction that never committed. With the `with` block the
  order is always: commit succeeds → build the response.
- **Interview:** "A 201 must mean the row is durable, so the commit happens inside the
  endpoint before the response exists."

### 19. Errors are RFC 9457 problem+json, from one place
- **What:** `errors.py` turns three kinds of failure into the same shape
  (`type`, `title`, `status`, `detail`, `instance`):
  1. domain errors: subclasses of `ProblemError` (e.g. `AccountNotFoundError`, 404),
     raised by services, which know nothing about HTTP responses;
  2. framework errors: validation (422), unknown route (404), wrong method (405, keeps
     the `Allow` header);
  3. anything unexpected: 500 (see 20).
- **`type` is the contract.** Clients branch on it, never on the `detail` text. Ours are
  absolute URLs that point at [problems.md](problems.md) (RFC 9457 recommends absolute
  and dereferenceable). Errors that say nothing beyond the HTTP status use `about:blank`,
  as the RFC defines.
- **Validation errors list only `loc`, `msg`, `type`.** Pydantic also offers `input` (the
  submitted value, which might be a secret, echoed back) and `ctx` (may hold objects
  that aren't JSON-serialisable and would crash the handler).
- **OpenAPI is honest:** each route documents its problem responses under
  `application/problem+json`, and FastAPI's default 422 schema (which we never send) is gone.
- **Interview:** "Every error has a stable machine-readable `type`. The format is the
  standard RFC 9457, so clients can parse every error the same way."

### 20. The 500 handler is a middleware *inside* the request-id middleware
- **What:** `UnhandledErrorMiddleware` catches any exception, logs it with its traceback,
  and sends a 500 problem. It is added before `RequestIdMiddleware`, so it runs inside it.
- **Why not `app.add_exception_handler(Exception, ...)`?** Starlette runs that handler
  in `ServerErrorMiddleware`, the *outermost* layer, outside our request-id middleware.
  The 500 would then go out without `X-Request-ID`, which is exactly the response you
  most need to trace.
- **If headers were already sent** it re-raises: you can't change a response that has started.
- **The client sees nothing internal**, only "Internal Server Error". The details are in
  the log line, found by request id.
- **Interview:** "Middleware order decides what a 500 looks like. I put the catch-all
  inside the request-id layer so even crashes are traceable."

### 21. Strict input: integer cents, no smuggled fields
- **`AmountCents = StrictInt, gt=0, le=10**12`.** Rejects `100.0`, `"100"` and `True`.
  Python's `bool` is a subclass of `int`, so without strict mode `true` would be 1 cent.
  Defined now (unit-tested); transfers use it in Phase 4.
- **Strict per field, not `strict=True` on the model:** FastAPI validates the decoded
  JSON in Python mode. There, a model-wide strict mode would also reject UUIDs and
  datetimes sent as JSON strings.
- **`extra="forbid"` on `AccountCreate`:** `{"balance_cents": 100}` or `{"is_system": true}`
  gets a 422, not silently dropped. That is the API layer of "money only enters by a transfer".
  The DB layer is the column-limited INSERT grant from Phase 2.
- **Currency:** format only (`^[A-Z]{3}$`), not a list of real ISO codes. An account in a
  made-up currency can never be funded, because no system account exists for it.
- **Account id in the path is bounded to BIGINT (`1..2^63-1`).** Without the bound,
  `/accounts/9223372036854775808` reaches Postgres, overflows, and becomes a 500.
- **Interview:** "Input is rejected at the edge with a precise 422. The database
  constraints are the second line, not the first."

### 22. App factory, no import-time side effects
- **What:** `uvicorn ledger.main:create_app --factory`. There is no module-level `app`.
- **Why:** `database_url` is now required. A module-level `app = create_app()` would read
  settings (and fail) the moment any test imported `ledger.main`. Tests build apps with
  their own settings. Creating the engine doesn't connect, and the pool is disposed on shutdown.

### 23. `tables.py` mirrors the migrations, and a test proves it
- **What:** SQLAlchemy Core `Table`s for building queries. The schema itself still comes
  only from the hand-written migrations.
- **Risk:** two definitions of the same schema drift apart.
- **Guard:** `test_tables.py` reflects each table from the migrated DB and compares
  column names, types and nullability.

### Gotchas hit in Phase 3
- **`create_app()` inside a test body broke `caplog`.** `configure_logging` replaces the root
  log handlers, including the one pytest adds for the test. Fix: build the app in a fixture,
  which runs before pytest attaches its call-phase handler.
- **`log.exception(...)` stores `exc_info=True`, which is resolved lazily.** Format the
  record outside the `except` block and the traceback is gone. Fix: pass the exception
  object, `log.error(..., exc_info=exc)`.
- **structlog's `dict_tracebacks` logged every frame's local variables.** A traceback from
  the write path could have put request bodies or connection strings into the logs.
  Switched to `ExceptionDictTransformer(show_locals=False)` and a test asserts no locals.
- **FastAPI files an extra response `model` under `application/json`**, even if you list
  `application/problem+json`. A small `openapi()` override moves it.
- **Proving the tests can fail:** removed `extra="forbid"` (5 tests red), removed the
  BIGINT bound on the id (3 red), made the timeouts session-level instead of local (1 red).

---

## Phase 4: Transfers & locking

### 24. Lock both accounts, always in ascending id order
- **What:** `lock_accounts(conn, ids)` in `services/locking.py` is the only code that locks
  account rows: `SELECT … WHERE id IN (…) ORDER BY id FOR UPDATE`.
- **Why the order matters:** transfer 1 (A→B) locks A, transfer 2 (B→A) locks B. Now
  each waits for the other's row: a **deadlock**. Postgres detects it after
  `deadlock_timeout` (1 s) and kills one, which is a 500 to the client. If everyone locks
  the lower id first, whoever gets the lower id can always go on to get the higher one.
  A cycle can't form.
- **Why one statement is enough:** Postgres locks rows as the query returns them (the
  LockRows step sits above the Sort in the plan), so `ORDER BY id` is the lock order.
  Docs warning: under READ COMMITTED, `ORDER BY … FOR UPDATE` can return rows out of
  order if a concurrent update changes the *sort key*. Our sort key is `id`, which
  never changes.
- **Ids that don't exist** are just missing from the result; the transfer turns that into a 404.
- **Interview:** "Deadlocks need a cycle of waits. A single global lock order makes a
  cycle impossible, and the order is a line of SQL I can point to."

### 25. Check *after* locking (no check-then-act race)
- **Order in `post_transfer`:** same account? (no DB needed) → lock both → both exist? →
  same currency? → enough funds? → write.
- **Why after the lock:** if I read the balance without a lock, two concurrent transfers
  could both see 100, both pass "100 ≥ 80", and both withdraw. That's a
  **time-of-check/time-of-use** race. Under `FOR UPDATE`, the second transfer waits
  and then reads the *new* balance (READ COMMITTED re-reads the locked row).
- **Interview:** "Validation and write happen under the same row lock, so what I
  checked is still true when I write."

### 26. Relative balance updates, and Postgres as the backstop
- **What:** `UPDATE accounts SET balance_cents = balance_cents + :delta` rather than
  `SET balance_cents = :new_value`.
- **Why:** with the lock either form is correct, but the relative form can't lose an
  update even if a code path ever forgot to lock first.
- **Backstop proven:** a test makes the code believe the account allows overdraft. The
  code then lets a too-big transfer through, and `CHECK (allow_overdraft OR balance_cents >= 0)`
  rejects it. The client gets a 500 (a bug), but **no money moves**.
- **Interview:** "If my funds check has a bug, the worst case is a 500, not an overdraft."

### 27. The one rule only the code enforces: same-account transfers
- **Found by mutation testing:** with the same-account check removed, Postgres
  *accepted* the transfer: −x and +x on one account sum to zero and the balance is
  unchanged. Only the test caught it.
- **Harmless but wrong** (a no-op transaction in the history). A DB-level option would be
  `UNIQUE (transaction_id, account_id)` on entries. Not added: it is not one of the
  money invariants, and it would forbid legitimate multi-leg designs later.

### 28. One DB transaction for the whole write, and a test that proves it
- The service never commits. The endpoint's `with db.transaction()` wraps steps 3–5, so
  any exception rolls back the transaction row, the entries and the balance updates together.
- **Proof:** a test makes the *second* balance update crash, after the transaction, both
  entries and the first balance update were written. Response is 500 and the database
  snapshot is identical to before.
- Every rejection (404/422) is also asserted to leave the snapshot unchanged
  (transaction count, entry count, every balance).

### 29. One log event per transfer attempt
- `transfer.committed` (transaction id, accounts, amount, duration) is logged **after**
  the `with` block, i.e. after COMMIT. Logging inside would claim a commit that
  might still fail (deferred trigger).
- `transfer.rejected` carries `reason` = the problem slug, so rejections can be counted
  by cause. Both carry the request id automatically.

### 30. Smaller decisions
- **Response from `RETURNING`**, not a second SELECT. A test asserts
  `GET /transactions/{id}` returns exactly the POST body, so the two code paths can't drift.
- **Ids are strict in the body, lax in the path.** A path is always text (`"42"` must
  parse), but in JSON `"42"` or `42.0` for an id is a client bug.
- **`FetchedValue()` on `transactions.id`:** tells SQLAlchemy the server generates the key
  (`gen_random_uuid()`) without copying the expression from the migration.

### Gotchas hit in Phase 4
- **A mutation that survived:** removing `ORDER BY id` didn't fail the lock-order test,
  because with two ids Postgres reads the primary-key index in ascending order anyway.
  Correct by accident is not a guarantee, so a second test pins `ORDER BY accounts.id`
  and `FOR UPDATE` in the compiled SQL.
- **How the lock-order test works:** connection 1 locks the *higher* id. A thread calls
  `lock_accounts([high, low])` and blocks (seen in `pg_locks WHERE NOT granted`).
  Connection 3 then tries `FOR UPDATE NOWAIT` on the *lower* id and gets
  `LockNotAvailable`. So the thread took the lower id first, although it was passed second.
- **SQLAlchemy warned** that the UUID primary key had no default. Pytest now runs with
  `filterwarnings = error`, so a warning like that fails the build.
- **Other mutation checks:** locking in argument order (1 test red), no funds check
  (3 red: the DB CHECK still stops it, but as a 500), no same-account check (1 red).

---

## Phase 5: Idempotency (ADR 0003)

### 31. The problem idempotency solves
- A client sends a transfer and the connection drops. Did it happen? The client can't
  know, so it must be able to **retry safely**: the retry must not move money again,
  and must get the same answer as the first attempt.
- **What:** the client sends `Idempotency-Key: <unique per logical request>`. Same key
  and same body means "this is a retry". The server remembers the response per key.
- **Interview:** "Network failures make the client's view ambiguous. The key turns
  'at least once' retries into an exactly-once effect."

### 32. The key row commits with the entries (the most important rule)
- Steps 1, 2 and 6 run in the **same DB transaction** as the transfer.
- **Why:** if the key were saved in a separate transaction, two failure windows open:
  - transfer commits, then crash before saving the key → the retry moves money **twice**;
  - key saved first, then the transfer fails → the retry replays a success that **never happened**.
  In one transaction, both commit or neither does.
- **Proof:** a test crashes `idempotency.save` after the transfer is written. Result: 500,
  nothing persisted, and a retry with the same key moves the money exactly once.
  Mutation check: saving the key in its own transaction made 2 tests fail.
- **Interview:** "The idempotency record is part of the business write, not a cache next to it."

### 33. Step 1: a transaction-scoped advisory lock, try-only
- `pg_try_advisory_xact_lock(hashtextextended(key, 0))`: a lock on a *number*, not a row.
  The key row doesn't exist yet on the first attempt, so there is no row to lock.
- **`try`:** don't wait. A concurrent duplicate gets **409** immediately instead of holding
  a connection and a thread while it waits. The client retries and gets the replay.
- **`_xact_`:** released automatically at COMMIT/ROLLBACK. A session-level lock leaks if
  the code forgets to unlock, stays on the pooled connection, and breaks behind
  PgBouncer in transaction mode (the next statement may run on a different server connection).
- **Hash collisions** (two keys, same 64-bit hash) only cause a spurious 409. The lock
  decides who goes first; the key row decides what is written.
- **Why the retry sees the first request's row:** Postgres makes a commit visible
  *before* releasing that transaction's locks. So once B gets the lock, its next
  statement (READ COMMITTED takes a new snapshot per statement) sees A's key row.
- **Tested deterministically:** the test holds the advisory lock from another connection →
  409, nothing written; releases it → 201.

### 34. Step 2: replay, or 422 if the body differs
- **Hash** = `sha256(method \n path \n canonical JSON of the *validated* body)`.
  Hashing the validated model, not the raw bytes, means key order, whitespace and
  `"description": null` vs absent don't make a retry look different. The path is in the
  hash, so a key used on `/transfers` can't be replayed on a reversal endpoint.
- **Same hash → replay** the saved status and body, plus `Idempotent-Replayed: true`.
  It replays the *outcome*: it doesn't re-check funds that may have changed since.
- **Different hash → 422** `idempotency-key-reused`. That's a client bug (key reuse);
  silently replaying the old answer would hide it.

### 35. Only successes are stored
- A 422 (insufficient funds) rolls back the whole transaction, key row included. So the
  client can fund the account and retry **with the same key**. Tested.
- **Rejected:** storing failures too (some APIs do). Then a "temporarily insufficient"
  answer would be stuck on the key forever.

### 36. The primary key is the backstop (409)
- If two requests ever got past steps 1–2 together (a bug, or a lock-hash edge case),
  the second `INSERT INTO idempotency_keys` hits the PK, raises `UniqueViolation`,
  is mapped to 409, and **its transfer rolls back with it**.
- Tested by faking a lookup miss: second request → 409, no second transfer.

### 37. Byte-identical replays: canonical JSON
- JSONB normalises objects (it does not keep key order), so a replay rendered by FastAPI
  from JSONB would have different bytes than the original.
- Both the original and the replay are rendered with `canonical_json`
  (`sort_keys=True, separators=(",", ":")`), the same function used for the request hash.

### 38. The header: 400, not 422; visible ASCII only
- The parameter is optional in FastAPI's signature, so a missing header is our
  `400 idempotency-key-required` and not FastAPI's generic 422.
- 1–255 **visible ASCII** characters: the key is logged and compared byte for byte, so no
  spaces, control characters or Unicode lookalikes.

### 39. Retention and the purge command
- `ledger purge-idempotency-keys --older-than 24h` (typer). It runs as `ledger_app`, which
  has DELETE on `idempotency_keys` and on nothing else.
- **Contract:** retries are safe for at least 24 h. A retry after the purge is a new request.
- At scale you'd delete in batches (`… WHERE ctid IN (SELECT … LIMIT 10000)`) to keep
  transactions short. Not needed yet.

### Gotchas hit in Phase 5
- **NUL characters.** Postgres TEXT and JSONB can't store `\u0000`. A name or description
  containing one passed validation and then failed in Postgres as a 500. Now rejected
  at the edge (422).
- **Test helper bug:** `key or uuid4()` treated the empty-string key `""` as "no key", so the
  "empty key → 400" test sent a valid key. Fix: `uuid4() if key is None else key`.
- **Mutation checks:** no advisory lock (1 test red), no hash comparison (3 red), unique
  violation not mapped to 409 (1 red), key saved in its own transaction (2 red; note the
  sequential 5-retry test alone would not catch that one).

---

## Phase 6: Read paths & reversals (ADR 0004)

### 40. Keyset pagination, not OFFSET
- **What:** `WHERE account_id = :id AND id < :cursor ORDER BY id DESC LIMIT :limit + 1`.
  Served by the `(account_id, id DESC)` index: a range scan that starts at the cursor.
- **Why:** `OFFSET 5000` reads and throws away 5,000 rows, so deep pages get slower.
  Worse, it is **unstable**: an insert between two requests shifts every row by one,
  so the client sees a duplicate (or, newest-first with deletes, skips one). A cursor
  says "older than *this row*", which doesn't move.
- **`limit + 1`:** fetch one extra row to know whether a next page exists, without a
  `COUNT(*)`. Exactly `limit` rows left → `next_cursor = null`. Tested.
- **Rejected:** OFFSET (above); page numbers (same problem); a timestamp cursor
  (`created_at` isn't unique: two entries of one transaction share it).
- **Interview:** "Keyset pagination is O(page size) at any depth and stable under
  concurrent inserts, because the cursor names a row, not a position."

### 41. Why the walk can't miss an entry that commits late
- Identity ids are handed out at INSERT time, but transactions can **commit** in a
  different order. In general, id 100 could become visible after id 101, and a client
  that already paged past 101 would never see 100.
- **Here it can't happen per account:** every entry for an account is written while
  holding that account's `FOR UPDATE` lock, and the lock is held until COMMIT. So for
  one account, entry ids are assigned **in commit order**. A new entry always gets a
  higher id than everything already visible, and lands *before* the walk's start.
- Tested: walk 100 entries with `limit=7`, funding the account between every page →
  exactly the original 100, once each, in order.
- **Interview:** "The row lock that prevents double spending also makes per-account ids
  monotonic in commit order, and that is what makes the keyset walk safe."

### 42. Opaque cursor
- base64url of the last id, no padding. Opaque = clients pass it back unchanged; we
  can change the format later (add a direction, a version) without breaking them.
- We accept **only the exact form we produce**: decode, check it's a positive BIGINT
  in canonical digits, then re-encode and compare. Python's base64 decoder silently
  skips junk characters, so without the round trip `MT.A` would decode like `MTA`.
- A bad cursor is **400** `invalid-cursor` (the client sent something we never issued),
  a bad `limit` is 422 like every other validation error.
- Not signed: a forged cursor can only skip ahead in an account you can already read.
  With auth, you would sign it (HMAC) or bind it to the account.

### 43. Running balance with a window function
- `SUM(amount_cents) OVER (ORDER BY id ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)`
  = the account's balance right after each entry. The newest entry's value equals the
  cached `balance_cents`. Tested across page boundaries.
- `WHERE id < cursor` only removes **later** entries, so every running sum is still
  complete. (WHERE runs before window functions.)
- `CAST(... AS BIGINT)`: `SUM(bigint)` returns NUMERIC, which psycopg turns into a Python
  `Decimal`. Every value is a balance the account really had, so it fits in BIGINT.
- **Trade-off:** the window reads all of the account's entries older than the cursor, so
  a page costs O(history), not O(page). Fine at this size. At scale: store
  `balance_after_cents` on each entry at write time (we already hold the account lock
  and know the new balance), and have `reconcile` check it.

### 44. Reversals: a new transaction, never an edit
- Negate every entry of the original into a new `kind='reversal'` transaction with
  `reverses_id` set. History stays append-only; both rows are visible forever.
- Rules: whole transaction only; at most once (`UNIQUE (reverses_id)`); a reversal can't
  be reversed (post a new transfer instead); overdraft rules still apply.
- **"Would overdraft" is a real case:** Bob receives 25.00 and spends it. Reversing the
  original would take 25.00 from an empty non-overdraft account → 422. Fund Bob and
  retry with **the same key**: it works, because failures aren't stored (decision 35).

### 45. Check "already reversed" after locking
- Order: read the original (immutable, no lock needed) → lock its accounts (ascending
  id) → **then** check `reverses_id` → check funds → write.
- **Why after:** two reversals of one transaction lock the same accounts. The second
  waits; when it gets the locks, the first has committed, and the second's next
  statement (new snapshot under READ COMMITTED) sees it → 409. Same idea as checking
  funds after `FOR UPDATE` (decision 25).
- **Backstop:** `UNIQUE (reverses_id)`. The unique violation (constraint
  `transactions_reverses_id_key`) is mapped to 409; any other integrity error stays a 500.
- **Tested:** a deterministic race (first reversal holds the locks, second runs in a
  thread, the test waits until `pg_locks` shows it blocked, then commits the first →
  second raises `already reversed`), plus the backstop with the check faked out.
- Why no `FOR UPDATE` on the original transaction row? `ledger_app` has no UPDATE on
  `transactions`, and Postgres requires UPDATE privilege for row locks. Locking the
  accounts serialises reversals anyway.

### 46. One write path, one idempotency wrapper
- `services/posting.py::write_transaction` is the only code that inserts transactions,
  entries and balance updates. Transfers and reversals both call it, so the atomicity
  test (crash after the 1st balance update) now covers both.
- `api/idempotent.py::idempotent_write` runs steps 1, 2, 6 + logging + canonical
  rendering around any write. A new money-moving endpoint can't forget a step.
- The reversal's request hash uses the **parsed** UUID in the path: an upper-case id
  in the URL is the same request, not a key-reuse 422. No body, `{}` and
  `{"description": null}` are also the same request.

### Gotchas hit in Phase 6
- **Backstop test that tested the wrong guard.** After the first reversal Bob was back
  to 0, so the faked second reversal was stopped by the *funds* check, not the unique
  constraint. Fund Bob first so the only thing left to stop it is the constraint.
- **`pg_stat_activity` hides other roles' wait events** from a non-superuser; to wait
  until a session is blocked, poll `pg_locks WHERE NOT granted` (visible to everyone).
- **A thread pool + an open transaction deadlocks the test itself** if the pool's
  `with` block closes (it waits for the thread) before the transaction commits (which
  the thread waits for). Commit first, then collect the result.
- **A broken cursor hung the suite.** With the `id < cursor` filter removed, every page
  is the first page, and the test's "follow next_cursor" loop never ended. The walk
  helper now gives up after 1,000 pages and fails.
- **Mutation checks** (each guard removed, red tests): already-reversed check (3),
  unique-violation → 409 mapping (1), reversal funds check (1), reversal-of-reversal
  check (1), cursor filter ignored (4), `<=` instead of `<` (4), no `limit + 1` (5),
  no cursor round-trip check (2). Without the already-reversed check, the second
  reversal is usually stopped by the funds check (a 422 rather than a 409): the
  backstops stack.

---

## Phase 7: Concurrency proof

### 47. Test the real thing: uvicorn in a subprocess, two workers
- The suite starts `uvicorn ledger.main:create_app --factory --workers 2` on a free port and
  hits it over real HTTP with `httpx.AsyncClient`. TestClient runs the app in-process,
  in one event loop, which hides threadpool and connection-pool behaviour.
- **Two worker processes** on purpose: if correctness depended on anything in Python
  memory (a `threading.Lock`, a cache), two processes would break it. The only shared
  thing is Postgres, which is the point: the locks live in the database.
- Runs in an empty temp directory so a developer's `.env` can't leak into the server.
- Session-scoped: the server holds no state, so per-test `TRUNCATE` is enough.
- The server's JSON log goes to a file; each test asserts there are no `error` records
  since it started (an unhandled exception = a 500).

### 48. The storm test and what it asserts
- 10 accounts (2 may overdraw), each funded with 200.00; then N = 1,000 random transfers
  (random pair, 0.01–100.00) from 50 concurrent clients. Amounts are large next to the
  balances, so insufficient-funds rejections really happen (~15%).
- Asserts, in order:
  1. every response is 201 or 422 `insufficient-funds` (no 500 = no deadlock, no lock
     timeout, no constraint violation), and only non-overdraft accounts are ever short;
  2. exactly one transaction and two entries per 201, nothing for a 422;
  3. the 10 balances still sum to the same total, and each equals initial + the sum of
     the entries in the 201 responses (a client-side model);
  4. no non-overdraft balance is negative;
  5. reconciliation: every cached balance = SUM(entries), every transaction sums to 0,
     the ledger total is 0.
- **Reproducible:** the seed is random but printed in every assertion message;
  `LEDGER_STORM_SEED=… uv run pytest tests/concurrency/test_storm.py` replays it.
  `LEDGER_STORM_N` and `LEDGER_STORM_CONCURRENCY` scale it up locally.
- **Interview:** "I don't just assert no errors. I rebuild every balance from the
  successful responses and check it against the database, and I check the cached
  balances against the entries."

### 49. Opposite directions: the deadlock worst case
- 300 A→B and 300 B→A transfers, interleaved, 50 at a time. Every transfer needs both rows.
  With locks taken in (from, to) order, each opposite pair can deadlock.
- Result: 600 × 201, balances back where they started, no errors.

### 50. A negative control: prove the test *could* fail
- A test that always passes proves nothing. So: two raw-SQL transactions as `ledger_app`
  lock A then B, and B then A, with a barrier in between. Postgres detects the cycle
  (after `deadlock_timeout`, 1 s) and aborts exactly one with `DeadlockDetected`.
- `lock_timeout` is set to 10 s in that test, so the deadlock detector fires first
  (otherwise we'd get `LockNotAvailable` and prove something else).
- **Interview:** "I keep a test that deliberately locks in the wrong order and asserts
  Postgres deadlocks. It shows the scenario is real and that the suite would see it."

### 51. Races on one request
- **Same key ×20 at once:** exactly one transaction and one key row. Every other copy
  is a 409 `idempotency-key-in-use` (it arrived while the first was in flight) or a
  201 replay with the same id (it arrived after the commit).
- **Same transfer reversed ×20 with different keys:** idempotency can't help, so the
  account locks + already-reversed check must. Exactly one 201, nineteen 409
  `transaction-already-reversed`, one reversal row.

### Gotchas hit in Phase 7
- **Readiness check:** with `--workers`, the uvicorn supervisor binds the socket before
  starting workers, so connections just queue. One `/healthz` 200 is enough; you can't
  (and needn't) prove each worker is up.
- **S311 (ruff):** a seeded `random.Random` is flagged as "not cryptographic". It's test
  data that must be reproducible; one targeted `noqa` with the reason, not a rule change.
- **Failure is slow, not hung.** With a locking bug, each failing request waits out
  `deadlock_timeout` (1 s) or `lock_timeout` (5 s), so a broken build takes minutes
  instead of seconds. Still red, so acceptable; don't "fix" it by lowering the
  timeouts, which would make a healthy-but-slow CI runner flaky.
- **Mutation checks** (each change made, suite rerun):
  - lock in request order (from, to) → storm **and** opposite-direction tests red (500s
    from `DeadlockDetected`);
  - no `FOR UPDATE` → storm red (500s: deadlocks on the UPDATEs, and stale funds checks
    hitting the overdraft CHECK);
  - no advisory lock → **still green**: the `idempotency_keys` PK backstop turns the
    duplicates into 409s. Remove the PK → 409 mapping too → red (500s);
  - no already-reversed check → **still green**: `UNIQUE (reverses_id)` backstop. Remove its
    mapping too → red.
  The two "still green" results are the backstops doing their job; each layer is
  covered by its own targeted test in `tests/integration`.
- **Results (Apple M2, 8 GB, Postgres 16 in Docker, client and server on one laptop):**
  10/10 storm runs green with 10 different seeds; 276–494 req/s, p95 286–641 ms.
  One run with N = 10,000 and 100 clients: 9,570 committed, 430 insufficient funds,
  0 errors, 510 req/s. This is a correctness test, not a benchmark (Phase 10).

---

## Phase 8: Property-based tests

### 52. A stateful test against a model, not hand-picked examples
- Example tests check the cases I thought of. A Hypothesis `RuleBasedStateMachine`
  generates **sequences** of API calls (create account, fund, transfer, retry, reuse a
  key, reverse, bad requests) and checks every response against a **model**: a plain
  in-memory dict of balances, transactions and saved keys (`tests/property/model.py`).
- The model is deliberately dumb: no SQL, no locks, ~100 lines. If the API and the model
  disagree, one of them is wrong, and the model is small enough to trust.
- On a failure Hypothesis **shrinks** the run to the shortest sequence that still fails
  and prints it as code (`state.create_account(...)`), plus a `@reproduce_failure`
  blob to replay it exactly.
- **Interview:** "I describe the ledger twice, once as the real system and once as a
  ten-line-per-rule model, and let Hypothesis search for a sequence where they differ."

### 53. What is checked after every step
- **Against the model:** every balance, the number of transactions, entries and
  idempotency keys (a failed request must leave no key behind), no illegal negative balance.
- **Against the entries alone** (no model): every cached balance = `SUM(entries)`, every
  transaction sums to 0, the ledger sums to 0. Same SQL the storm test uses.
- **Per response:** status and problem `type` match the model's prediction; a new 201
  has the predicted entries, `kind`, `reverses_id` and description; a replay is
  **byte-identical** to the first response and has `Idempotent-Replayed: true`.

### 54. The model predicts errors in the same order as the code
- The first failing check wins, so the model mirrors the order: known key (replay /
  `idempotency-key-reused`) → same account → unknown account → currency → funds; for a
  reversal: unknown → is a reversal → already reversed → funds.
- `Request.fingerprint` = path + canonical body with `description` defaulted to null,
  because that is what the server hashes (the *validated* body).

### 55. Making the runs reach the interesting cases
- A first version mostly produced `same-account` (at the start the only account is the
  system account, so src = dst) and 404s (each bad-input rule was as likely as a real
  transfer). Fixes: transfers draw two *distinct* accounts; all bad inputs share one
  `invalid_request` rule.
- Edge amounts: an amount strategy that can also say "exactly the source's balance" or
  "balance + 1", resolved at the moment of the transfer. Plain random integers almost
  never land on those edges.
- The test counts every response kind and prints them with `-s`
  (`transfer committed: 322, transfer replay: 52, reversal transaction-already-reversed: 12 …`),
  so I can *see* that every outcome is reached, not just hope.

### 56. Mutation checks: does it catch real bugs?
Each bug injected into app code on its own, suite rerun:
- funds check gone (transfer or reversal) → caught (500 from the DB CHECK);
- replay ignores the body hash → caught; `sort_keys=False` in canonical JSON → caught
  (the replay comes back from JSONB in a different key order);
- currency check gone → caught; reversing a reversal allowed → caught;
- failed request saves its key (burns it) → caught;
- **funds check `<` → `<=`** (an exact-balance transfer rejected) → **survived**. A random
  transfer only reaches the funds check if the source has money, may not overdraw,
  *and* the destination has the same currency. Added a targeted rule,
  `spend_whole_balance`, that picks exactly such a pair. Now caught 5/5 with a fresh
  Hypothesis database each time.
- **Lesson:** "it passed" means nothing until you've seen it fail on a bug. Clear
  `.hypothesis/` when doing this, or you're only replaying the last failure.

### 57. The bug it found: invisible control characters in names
- First real run, shrunk to one step: `create_account(name='0\x1f')`. The API stored
  `'0\x1f'`; the model expected `'0'`.
- `\x1f` (ASCII "unit separator") is a control character. Python's `str.strip()` treats
  `\x1c`–`\x1f` as whitespace; Pydantic's `strip_whitespace` (Rust, Unicode `White_Space`)
  does not. So the name the API stored depended on which "strip" you asked, and
  `"Alice\x1f"` was accepted and displays exactly like `"Alice"`.
- **Fix:** an account name is a one-line label, so control characters (C0, DEL, C1) are
  now rejected with 422. Descriptions are free text and still allow them (only NUL is
  rejected, because Postgres can't store it).
- Pinned by a pure property test: for **any** string the API accepts as a name, the stored
  name equals `raw.strip()` and has no control characters. That test catches the bug
  every time; the state machine finds it only sometimes (it searches a much bigger space).
- Also pure properties: cursor `decode(encode(id)) == id`; any cursor string decodes to a
  valid id or a 400, never a 500; the request hash ignores JSON key order.

### 58. Profiles and speed
- `ci` (default): 60 runs × up to 30 steps, ~15 s locally. `HYPOTHESIS_PROFILE=thorough`:
  1,000 runs × up to 60 steps, for local soak runs.
  Result (M2 laptop): green, ~38,000 API calls, every outcome reached, 6.5 min.
- `deadline=None`: every step is real HTTP + SQL, so time per example depends on the
  machine; a deadline would only make CI flaky. `print_blob=True` so a CI failure can be
  replayed locally.
- Through `TestClient`, not the live uvicorn server: this suite is about *logic over
  sequences* (one request at a time); concurrency is Phase 7's job.

### Gotchas hit in Phase 8
- **The suite hung on the 2nd example.** The checking connection's last `SELECT` left a
  read transaction open (psycopg isn't autocommit), which holds an ACCESS SHARE lock;
  the next example's `TRUNCATE` needs ACCESS EXCLUSIVE and waited forever. Found with
  `pg_stat_activity` (`idle in transaction` + a `Lock` wait). Fix: the machine's
  `teardown()` rolls back, and `reset_db` sets `lock_timeout = 10s` so a repeat fails
  loudly instead of hanging.
- **`run_state_machine_as_test` wants a class**, not a factory function (mypy). A small
  subclass inside the test binds the fixtures: `class M(LedgerMachine): __init__ → super().__init__(env)`.
- **Function-scoped fixtures don't reset per example.** One pytest test = many Hypothesis
  examples, so the DB reset happens in the machine's `__init__`, not in a fixture.
- **A trailing `\x85` (NEL) is accepted, correctly.** It *is* Unicode whitespace, so both
  strips remove it before the pattern check. Only control characters *inside* a name are
  rejected; the unit test uses `"a\x85b"`.

---

## Phase 9: Reconciliation & observability

### 59. `ledger reconcile`: proving the cache is right
- **What:** `services/reconciliation.py` recomputes everything from `entries` and compares:
  each `balance_cents` = `SUM(entries)` for that account; each transaction's entries sum
  to 0 and there are at least 2; `SUM(balance_cents)` over all accounts = 0. Prints a JSON
  report (the account and `diff_cents`, or the transaction and its sum); exit 1 on any mismatch.
- **Why:** the cached balance (ADR 0002) is only safe if something can *prove* it matches.
  The DB triggers stop bad writes through the normal path; reconcile catches everything
  else: a manual `UPDATE` by an operator, a bug in a future migration, a restore gone wrong.
- **Exit code** so it can gate a deploy or page someone from cron; **JSON** so a machine can read it.
- **No `::bigint` cast on the sums:** SUM(bigint) is NUMERIC → `Decimal` → `int()` is exact.
  A corrupted ledger should be *reported*, not crash with an overflow.
- **Rejected:** checking in the API on every read (slow, and it's the same code checking
  itself); a materialized view (still a cache, same question).
- **Interview:** "The balance is a cache; the entries are the truth. `ledger reconcile`
  recomputes every balance from the entries in one snapshot and exits 1 naming the
  account and the difference. The storm test ends by running it."

### 60. One `REPEATABLE READ READ ONLY` snapshot
- **What:** `Database.snapshot()`: REPEATABLE READ, `SET TRANSACTION READ ONLY`, no
  statement timeout. All the checks run inside it.
- **Why:** under READ COMMITTED each *statement* gets a fresh snapshot. A transfer that
  commits between "sum the entries" and "read the balances" would show up as a false
  mismatch. REPEATABLE READ gives the whole *transaction* one snapshot, so every check sees
  the same ledger. MVCC means it takes no row locks: transfers keep going.
- **Why not SERIALIZABLE:** we only read, so there is no write skew to prevent; a read-only
  REPEATABLE READ is already consistent. (SERIALIZABLE READ ONLY DEFERRABLE would also work,
  but it can wait to start; not needed.)
- **READ ONLY:** a mistake in the reconciler can't write. The test asserts an INSERT fails.
- **No statement timeout:** a full scan of `entries` may take a while, and the API's 10 s
  would kill it. It blocks no one. Cost: a very long snapshot holds back VACUUM (the xmin
  horizon), so on a huge ledger you'd run it on a replica.
- **Test:** inside a snapshot, count accounts; commit a new account from another connection;
  count again: same number.
- **Interview:** "Reconcile does several queries, so it needs one snapshot for all of them:
  REPEATABLE READ, read-only. Under READ COMMITTED a transfer committing between two
  queries would look like a mismatch."

### 61. Test that it catches corruption, not just that it passes
- Corrupt a balance **as the owner role** (the app role can't): report names exactly that
  account, `diff_cents = 100`, ledger total 100, exit 1.
- An unbalanced transaction can't normally exist: the deferred trigger stops it at
  COMMIT. The test runs `ALTER TABLE entries DISABLE TRIGGER entries_balanced` *inside*
  its transaction (only the table owner can), inserts −90/+100, re-enables, and commits.
  DDL is transactional in Postgres, so the trigger is never off for anyone else.
- **Gotcha:** disable the trigger *before* inserting the entries. Postgres refuses to
  ALTER a table that has pending deferred trigger events.
- The test-only SQL `tests/pg.py::reconcile()` is gone: races, deadlocks and the property
  machine call the real service, and the storm test runs the installed `ledger reconcile`
  command as a subprocess (in an empty directory, so no `.env` leaks in).

### 62. Lock timeout → 503 + `Retry-After`
- **What:** `Database.transaction()` turns an `OperationalError` whose cause is
  `psycopg.errors.LockNotAvailable` (SQLSTATE 55P03, raised by `lock_timeout`) into
  `LockTimeoutError`: 503 problem+json, `type …#lock-timeout`, `Retry-After: 1`.
- **Why 503 and not 500:** nothing is broken; an account is busy (a hot account, or a
  stuck transaction holding its lock). 503 + Retry-After tells the client "try the same
  thing again shortly". Before this, it was a 500 with a traceback.
- **Why it is safe to retry:** the whole transaction rolled back, *including* the
  idempotency key row, so the retry with the same key runs fresh. The test proves it:
  503, database unchanged, release the lock, same key → 201.
- **Why in `db.transaction()`:** every endpoint gets it at once, and the services don't
  need to know about Postgres error codes.
- **Not mapped:** `statement_timeout` (57014, `QueryCanceled`) stays a 500. A slow
  statement is a bug or an overload to look at, not routine contention.
- **ProblemError.headers:** a class-level mapping the handler passes through, so a
  domain error can set response headers.
- **Interview:** "A lock wait past `lock_timeout` is contention, not a failure: the
  transaction rolled back with its idempotency key, so I return 503 with Retry-After and
  the client retries with the same key."

### 63. `/healthz` vs `/readyz`
- `/healthz` = **liveness**: the process answers; no DB. If it fails, restart the process.
- `/readyz` = **readiness**: `SELECT 1` through the normal pool. If the DB is down,
  503 `database-unavailable` and the load balancer stops sending traffic. Restarting the
  app would not fix the DB, which is why liveness must *not* check it (otherwise a DB
  outage turns into every app instance restarting over and over).
- **`connect_timeout=5`** on the engine: without it, connecting to an unreachable host
  waits for the OS TCP timeout (minutes), and the probe hangs instead of failing.
- Logs `readyz.database_unavailable` at **warning** with the driver's message (host,
  port, reason) and no traceback, since probes run every few seconds. The client gets no
  connection details.

### 64. Logs you can follow
- Already there from Phase 1: `request.completed` with method, path, status,
  `duration_ms`, `request_id`; ERROR level for any 5xx (so a lock timeout shows up in the
  storm test's error check).
- New: every `<event>.committed|replayed|rejected` has `idempotency` =
  `new` | `replayed` | `conflict` (409, in flight) | `mismatch` (422, key reused). A
  rejected request whose key was new (e.g. insufficient funds) is `new`: the key was
  not seen before, and it is still free.
- **Why a field and not only the event name:** you can count outcomes with one query
  (`jq 'select(.idempotency=="conflict")'`); a spike in `conflict` means clients retry
  too aggressively.
- **Test:** a transfer with `X-Request-ID: trace-t1` gives exactly two app lines,
  `transfer.committed` and `request.completed`, both with `trace-t1`. This proves the
  contextvar bound in the async middleware reaches the sync endpoint's threadpool
  thread (anyio copies the context into the worker thread).

### Gotchas in Phase 9
- **`computed_field` + `@property`** needs `# type: ignore[prop-decorator]` under mypy
  strict (a known Pydantic/mypy wrinkle). It puts `ok` last in the JSON output.
- **`SET TRANSACTION READ ONLY` must be the first statement** of the transaction, before
  the `set_config` for timeouts.
- **RUF012 on `headers = {...}`** in a subclass: the `ClassVar` annotation on the base
  isn't inherited by ruff's check. Annotate the override too.
- **Docker wasn't running** → every DB test errors in fixture setup, not in the test.
  Start Docker Desktop first.

---

## Phase 10: Ship it

### 65. The image
- **Multi-stage:** a build stage with uv installs dependencies, then the app, into
  `/app/.venv`. The runtime stage copies only that venv, `alembic.ini` and `migrations/`.
  No compiler, no uv, no tests in the final image.
- **Layer order for caching:** `uv sync --no-install-project` with only `uv.lock` and
  `pyproject.toml` mounted, *then* copy `src/`. Editing code doesn't reinstall dependencies.
- **`--no-editable`:** the package is installed into site-packages, not linked to
  `/app/src`, so the runtime image doesn't need the source tree.
- **Same base image in both stages:** the venv's `python` is a symlink to
  `/usr/local/bin/python3`; a different base would break it.
- **Non-root, numeric `USER 10001:10001`**, and the code is owned by root, so a
  compromised process can't rewrite it. Numeric so a platform can check "non-root"
  without reading `/etc/passwd`.
- **Exec-form `CMD`:** uvicorn is PID 1 and gets SIGTERM directly, for a graceful
  shutdown. Shell form would put `sh` in between, which doesn't forward signals.
- **`.dockerignore` is an allowlist** (`*` then `!src/` …): a new secret file in the repo
  can't leak into the image by accident.
- `WEB_CONCURRENCY` sets uvicorn's worker count (uvicorn reads it as the default for `--workers`).
- **Interview:** "Two stages, dependencies cached separately from code, non-root, exec
  form so SIGTERM reaches uvicorn, and an allowlist so nothing unexpected gets in."

### 66. `docker compose up` = db → migrate → api
- `migrate` is a one-shot service using the same image (`alembic upgrade head` as
  `ledger_owner`); `api` waits for `service_completed_successfully`, and `migrate` waits
  for the db healthcheck. The API container only ever gets the `ledger_app` URL.
- Defaults for every variable, so it works with no `.env`. Tested from a clean copy of
  the repo with a fresh volume: healthy in about 12 s (image cached).
- CI's `image` job does the same, then runs the smoke test and `ledger reconcile`: the
  thing we ship is tested, not just the source.

### 67. Benchmark: what the numbers say
- k6, 60 s, 50 clients, random transfers. 100 accounts: 644/s with 2 workers, 897/s with 4.
  **More workers → more throughput** means the limit is Python CPU, not Postgres locks.
- **Hot pair** (2 accounts): every transfer needs the same two row locks, so they run
  one at a time. Median stays low (52 ms), but p99 is 1.37 s: that's the lock queue.
  No 503s, so no wait reached the 5 s `lock_timeout`.
- 422 insufficient funds is counted as a correct answer (`expectedStatuses(201, 422)`);
  any other status fails the run (`http_req_failed rate==0`).
- **Interview (hot accounts):** "Throughput on one account is bounded by how long its
  row lock is held. Fixes: keep the transaction short (already ~ms), split the account
  into sub-accounts, or batch postings to it."

### 68. Deploy: Fly.io + Neon (ADR 0005)
- Neon free ($0) + one Fly 256 MB machine that stops when idle. Same region (Fly `iad`,
  Neon AWS us-east-1) so each query is a short round trip; a transfer makes several.
- **Roles in a managed DB:** no superuser there. `scripts/provision_db.py` uses the
  admin role (CREATEROLE + CREATEDB) to create `ledger_owner`, `ledger_app` and the
  database. Postgres 16 gotcha: to `CREATE DATABASE … OWNER ledger_owner` you must be a
  *member* of `ledger_owner` (creating a role gives admin option, not membership), hence
  `GRANT ledger_owner TO current_user`. Tested against a non-superuser admin in a
  throwaway container: provision → migrate → app → smoke test.
- `CREATE ROLE … PASSWORD` takes no bind parameters, so the password is composed
  client-side with `sql.Literal` (safely quoted), never with an f-string.
- Passwords go from the script to `fly secrets import` on stdin: never printed, never
  in shell history, never on a command line.
- **Migrations as `release_command`:** they run before new machines start; if one fails,
  the deploy stops and the old version keeps serving. Trade-off: Fly secrets are per app,
  so API machines also hold the owner URL (the code never reads it).
- **CD:** `deploy` needs `check` and `image`, runs only on pushes to `main` and only when
  `vars.FLY_APP` is set, then smoke-tests the live URL. The workflow's
  `cancel-in-progress` is now PR-only: a newer push must never kill a deploy halfway.
- **First deploy, for real:** Fly built the image remotely (64 MB compressed), gave the app
  a free *shared* IPv4 plus an IPv6 (a dedicated IPv4 costs extra), ran `alembic upgrade head`
  as the release command, then started one machine (`--ha=false`; the default is two).
  `scripts/smoke.py` passed against the live URL, and `fly ssh console -C "ledger reconcile"` was ok.
- **Neon project version is fixed at creation.** The first project was Postgres 18; rather than
  move local/CI to 18, a new Postgres 16 project was created, so prod matches what the tests run.
- Direct Neon endpoint, not the pooler. If a pooler is added later, our code is safe in
  PgBouncer transaction mode: only `SET LOCAL` and `pg_try_advisory_xact_lock`.

### 69. Coverage
- `pytest-cov`, branch coverage, `fail_under = 90` in pyproject, so CI fails below 90 %.
  Currently 99 %. A markdown table goes to the GitHub job summary.
- Code run in subprocesses (live uvicorn, the CLI in the storm test) isn't measured;
  the same code is covered in-process by other tests.
- **Interview:** "Coverage is a floor, not a goal. What I trust is the mutation check from
  Phase 8: inject bugs and see the suite fail."

### Gotchas in Phase 10
- `docker images` "Size" (345 MB) counts more than the layers; the real content is
  ~120 MB base + ~110 MB venv (SQLAlchemy and uvloop are the biggest; bytecode is compiled).
- The README's sample `ledger reconcile` output and benchmark numbers come from real runs.
  Re-measure rather than edit them by hand.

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
10. Why must the commit happen before the HTTP response is built?
11. Why `SET LOCAL` instead of `SET` for timeouts? What breaks with a connection pool?
12. A client sends `{"amount": true}`. What happens, and why does Python make this a trap?
13. Why is the 500 handler a middleware and not an `Exception` handler?
14. Why does a validation error not echo the submitted values back?
15. Two transfers A→B and B→A run at once. Walk through the deadlock, and how lock order prevents it.
16. Why must the funds check happen after `FOR UPDATE`, not before?
17. Your funds check has a bug. What stops an overdraft, and what does the client see?
18. Where exactly does a transfer commit, and why is `transfer.committed` logged after it?
19. A test passes with and without your `ORDER BY`. Is the `ORDER BY` needed? How do you test it?
20. Why must the idempotency row be written in the same transaction as the entries? Name both failure windows.
21. Why an advisory lock and not `SELECT … FOR UPDATE` on the key row?
22. Why `pg_try_advisory_xact_lock` and not `pg_advisory_lock`?
23. A transfer failed with insufficient funds. Can the client retry with the same key? Why?
24. Two different keys hash to the same advisory lock number. What happens?
25. How do you make a replay byte-identical when the body is stored as JSONB?
26. Why keyset pagination over OFFSET? Show an insert that makes OFFSET return a duplicate.
27. Identity ids aren't assigned in commit order. Why is the keyset walk still safe here?
28. Why must the cursor be opaque? What do you accept, and why the round-trip check?
29. How is the running balance computed, what does a page cost, and how would you make it O(page)?
30. Two reversals of the same transaction arrive at once with different keys. Walk through it.
31. Why can't a reversal be reversed? Why reject a reversal that would overdraw?
32. How do you prove a concurrency test would catch a deadlock if one were possible?
33. Why run the test server with two worker processes?
34. Your storm test passes. What exactly did it prove, and what did it not prove?
35. Remove the advisory lock. Does the idempotency race test fail? Why or why not?
36. What is a stateful property test, and why is the model kept so simple?
37. Your property test passes. How do you know it would catch a bug? What did it miss at first, and why?
38. Hypothesis found `name='0\x1f'`. What was wrong, and why was the fix in the API and not the test?
39. Why does every Hypothesis example start from a TRUNCATEd database? What hung, and why?
40. Why no `deadline` in the Hypothesis profile? What would happen in CI with one?
41. Your balance column is a cache. Walk through how `ledger reconcile` proves it's right, and what it does when it isn't.
42. Why does reconcile need REPEATABLE READ? What false alarm would READ COMMITTED give?
43. A transfer hits `lock_timeout`. What does the client see, and why is retrying with the same key safe?
44. Why must `/healthz` not check the database, while `/readyz` must?
45. How would you follow one failed transfer through the logs?
46. Walk through your Dockerfile. Why two stages? Why does layer order matter? Why exec-form CMD?
47. How do migrations run in production, and what happens to live traffic if one fails?
48. Throughput went up with more workers. What does that tell you? What changes with one hot account?
49. Your managed Postgres has no superuser. How did you create the two roles, and what Postgres 16 rule did you hit?
50. Why is `cancel-in-progress` off for pushes to main?
