# ADR 0001: Stack choices (sync FastAPI, SQLAlchemy Core, READ COMMITTED)

- Status: accepted
- Date: 2026-12-16

## Context

The service moves money. The design priorities, in order, are: correctness that can
be proven, then code that is easy to reason about, then throughput. Every write path
must show plainly where a transaction starts and ends and which rows it locks.

## Decision

- **Python 3.13 + uv.** One lockfile for app and tooling. Pre-commit and CI run the
  ruff and mypy versions pinned in it.
- **FastAPI + Pydantic v2.** Typed request and response models (`StrictInt` for money),
  plus OpenAPI docs generated from them.
- **Sync `def` endpoints**, which run in FastAPI's threadpool. Concurrency control lives
  in Postgres row locks, not the event loop. A synchronous handler keeps
  `BEGIN … COMMIT` as one visible block, and no `await` inside a transaction can hand
  control to other work while locks are held. Request-scoped log context still works
  because Starlette copies `contextvars` into the worker thread.
- **SQLAlchemy 2.0 Core (not the ORM) + psycopg 3.** Every statement and every
  `FOR UPDATE` is written out. There is no unit-of-work flush to decide when SQL runs.
- **PostgreSQL 16, READ COMMITTED + explicit `SELECT … FOR UPDATE`.** The transfer
  locks the rows it changes, in ascending id order. That is enough to serialize
  conflicting transfers deterministically. SERIALIZABLE would add serialization
  failures and a retry loop without catching any anomaly these locks allow.
- **structlog JSON logs** with a request id (`X-Request-ID` in and out) bound to every
  line of a request.

## Consequences

- Throughput is bounded by the threadpool size (default 40) and the DB pool, not by
  async I/O. That is acceptable here; switch to async only if a benchmark shows the
  need.
- Every locking statement is hand-written, so the locking helper must be the single
  place that locks accounts (`services/locking.py::lock_accounts`).
- Tests need a real Postgres (testcontainers). SQLite cannot reproduce row locks,
  deferred constraints or advisory locks.
