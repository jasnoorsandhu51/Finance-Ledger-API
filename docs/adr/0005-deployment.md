# ADR 0005: Deployment (container, Fly.io, Neon, CD)

- Status: accepted
- Date: 2026-12-17

## Context

The API should run somewhere public, deployed automatically from `main`, for a few
dollars a month at most. Production must keep the same least-privilege split as
local: migrations run as `ledger_owner`, the API connects as `ledger_app`.

## Decision

- **One image** (multi-stage Dockerfile, uv, non-root UID 10001, code not writable by
  the app user). The same image runs the API, migrations (`alembic upgrade head`) and
  `ledger reconcile`. `docker compose up` runs Postgres, then migrations, then the API.
- **App on Fly.io**: one `shared-cpu-1x` 256 MB machine, one uvicorn worker, stopped
  when idle and started on the next request. A machine gets traffic only once
  `/readyz` (database reachable) passes.
- **Postgres on Neon (free plan)**, Postgres 16, in AWS us-east-1 next to Fly's `iad`.
  Reached over TLS (`sslmode=require`) on the direct, unpooled endpoint: one small app
  doesn't need a pooler. If one is added later, transaction-mode pooling is safe for
  this code, which uses only `SET LOCAL` and transaction-scoped advisory locks (ADR 0003).
- **Roles are provisioned once** by `scripts/provision_db.py` with Neon's admin role
  (CREATEROLE, not superuser). It creates the two roles and the database, and puts
  the two URLs into Fly secrets without printing them.
- **Migrations run as Fly's `release_command`** before new machines start; a failed
  migration aborts the deploy and the old version keeps serving.
- **CD**: on a push to `main`, the `deploy` job runs after the `check` (lint, types,
  tests, coverage ≥ 90 %) and `image` (build the image, `docker compose up`, smoke
  test, reconcile) jobs pass. It deploys and then runs `scripts/smoke.py` against the
  live URL. Runs on `main` are never cancelled by a newer push.

## Consequences

- Cost: Neon free is $0. The Fly machine is about $2/month if it never stops, less
  when idle. Rejected: Fly Managed Postgres ($4+/month, private network). It's the
  better choice for a real service but not needed for a demo.
- Cold starts: the first request after a quiet period wakes both the machine and the
  Neon compute, which takes a few seconds. The smoke test allows for it.
- Fly secrets are per app, so the release machine's owner URL is also present on API
  machines. The API never reads it (only `MigrationSettings` does). Running migrations
  from CI instead would keep it off the machines, but then a schema change would no
  longer be part of the deploy, and the database would have to be reachable from CI.
- The demo has no authentication or rate limiting: anyone can create accounts and
  move demo money. Neon's free limits cap the damage. Real use needs API keys (or
  OAuth) with idempotency keys scoped per client.
