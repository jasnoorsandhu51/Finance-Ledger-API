# Deploying to Fly.io + Neon

One-time setup, then every merge to `main` deploys itself. Why this setup:
[ADR 0005](adr/0005-deployment.md).

## 1. Database (Neon)

1. Create a Neon project: Postgres **16**, region **AWS US East (N. Virginia)**.
2. Copy the connection string of the default role (`neondb_owner`). Use the
   **direct** connection, not the pooled one (no `-pooler` in the host name).

## 2. App (Fly.io)

```bash
brew install flyctl
fly auth login
fly apps create <app-name>          # names are global, e.g. ledger-api-<you>
```

## 3. Roles and secrets

Creates `ledger_owner` and `ledger_app` and the `ledger` database, and stores
`LEDGER_OWNER_DATABASE_URL` and `LEDGER_DATABASE_URL` as Fly secrets. The passwords
are generated and never printed.

```bash
export ADMIN_DATABASE_URL='postgresql://neondb_owner:…@ep-….us-east-1.aws.neon.tech/neondb?sslmode=require'
uv run python scripts/provision_db.py --app <app-name>
unset ADMIN_DATABASE_URL
```

## 4. First deploy

Without `--ha=false` the first deploy starts two machines. Later deploys keep the count.

```bash
fly deploy --app <app-name> --ha=false   # builds, runs migrations, starts one machine
python3 scripts/smoke.py https://<app-name>.fly.dev
```

## 5. Continuous deployment

```bash
fly tokens create deploy --app <app-name> | gh secret set FLY_API_TOKEN
gh variable set FLY_APP --body <app-name>
```

From then on, every push to `main` that passes CI is deployed and smoke-tested.
The `deploy` job is skipped while `FLY_APP` is unset.

## Operations

Machines stop when idle; `fly ssh console` needs a running one (`fly machine start`).

```bash
fly logs --app <app-name>                              # JSON logs; filter by request_id
fly ssh console --app <app-name> -C "ledger reconcile" # exit 1 on any mismatch
fly ssh console --app <app-name> -C "ledger purge-idempotency-keys --older-than 24h"
```
