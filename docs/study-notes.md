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

## Practice questions so far
1. Why sync endpoints for a ledger? What would make you switch to async?
2. What problem does SERIALIZABLE solve that `FOR UPDATE` doesn't?
3. How does a request id reach log lines written from a threadpool thread?
4. Why not trust the client's `X-Request-ID` as-is?
