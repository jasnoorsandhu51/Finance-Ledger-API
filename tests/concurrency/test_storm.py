"""The storm: many concurrent random transfers between a few accounts, over real HTTP.

Sizes come from the environment so the same test can run bigger locally:
LEDGER_STORM_N (transfers), LEDGER_STORM_CONCURRENCY (clients in flight),
LEDGER_STORM_SEED (to replay a failing run).
"""

import json
import os
import random
import statistics
import subprocess
import sysconfig
import uuid
from collections import Counter
from pathlib import Path

import httpx2 as httpx
import pytest

from ledger.errors import PROBLEM_TYPE_BASE
from tests.concurrency.conftest import LiveServer
from tests.concurrency.load import Call, fire
from tests.http import create_account, fund
from tests.pg import Conn, PgServer, count

pytestmark = pytest.mark.slow

N = int(os.environ.get("LEDGER_STORM_N", "1000"))
CONCURRENCY = int(os.environ.get("LEDGER_STORM_CONCURRENCY", "50"))
SEED = int(os.environ.get("LEDGER_STORM_SEED", str(random.SystemRandom().randrange(2**32))))

ACCOUNTS = 10
OVERDRAFT_ACCOUNTS = 2  # the last two may go negative
FUNDING = 20_000
MAX_AMOUNT = 10_000  # large next to FUNDING, so insufficient funds really happens

INSUFFICIENT_FUNDS = PROBLEM_TYPE_BASE + "insufficient-funds"


def test_storm(
    live_server: LiveServer, pg_server: PgServer, owner_conn: Conn, tmp_path: Path
) -> None:
    ctx = f"seed={SEED} (rerun with LEDGER_STORM_SEED={SEED})"
    rng = random.Random(SEED)  # noqa: S311 - reproducible test data, not secrets

    with httpx.Client(base_url=live_server.base_url, timeout=30) as client:
        ids = [
            int(
                create_account(
                    client, name=f"storm-{i}", allow_overdraft=i >= ACCOUNTS - OVERDRAFT_ACCOUNTS
                )["id"]
            )
            for i in range(ACCOUNTS)
        ]
        for account_id in ids:
            fund(client, account_id, FUNDING)
    overdraft = set(ids[ACCOUNTS - OVERDRAFT_ACCOUNTS :])

    before = _balances(owner_conn, ids)
    entries_before = count(owner_conn, "entries")
    transactions_before = count(owner_conn, "transactions")
    log_offset = live_server.log_offset()

    calls = []
    for _ in range(N):
        src, dst = rng.sample(ids, 2)
        calls.append(
            Call(
                "POST",
                "/transfers",
                json={
                    "from_account_id": src,
                    "to_account_id": dst,
                    "amount_cents": rng.randint(1, MAX_AMOUNT),
                },
                headers={"Idempotency-Key": str(uuid.UUID(int=rng.getrandbits(128)))},
            )
        )

    run = fire(live_server.base_url, calls, CONCURRENCY)

    # 1. Every response is a success or a clean insufficient-funds rejection:
    #    no 500 (a deadlock or lock timeout would be one), no 409.
    assert set(run.statuses()) <= {201, 422}, (run.statuses(), ctx)
    rejected = [o for o in run.outcomes if o.status == 422]
    assert all(o.body["type"] == INSUFFICIENT_FUNDS for o in rejected), ctx
    # Only accounts without overdraft can be short of funds.
    assert not {o.call.json["from_account_id"] for o in rejected} & overdraft, ctx
    assert live_server.errors_since(log_offset) == [], ctx

    # 2. Exactly the successful transfers were written: 1 transaction + 2 entries each.
    succeeded = [o for o in run.outcomes if o.status == 201]
    assert count(owner_conn, "transactions") - transactions_before == len(succeeded), ctx
    assert count(owner_conn, "entries") - entries_before == 2 * len(succeeded), ctx

    # 3. Money is conserved, and every balance is exactly what the 201s add up to.
    after = _balances(owner_conn, ids)
    assert sum(after.values()) == sum(before.values()), ctx
    expected = Counter(before)
    for o in succeeded:
        for entry in o.body["entries"]:
            expected[entry["account_id"]] += entry["amount_cents"]
    assert after == dict(expected), ctx

    # 4. No account that may not overdraw is negative.
    assert all(after[a] >= 0 for a in ids if a not in overdraft), (after, ctx)

    # 5. `ledger reconcile` agrees: cached balances = entries, every transaction
    #    balances, ledger = 0.
    result = _ledger_reconcile(pg_server, tmp_path)
    assert result.returncode == 0, (result.stdout, result.stderr, ctx)
    report = json.loads(result.stdout)
    assert report["ok"], ctx
    assert report["checked"]["entries"] == count(owner_conn, "entries"), ctx

    latencies = sorted(o.latency_ms for o in run.outcomes)
    q = statistics.quantiles(latencies, n=100)
    print(  # visible with -s; quoted in the README
        f"\nstorm: {N} transfers, {CONCURRENCY} concurrent clients, {ACCOUNTS} accounts: "
        f"{len(succeeded)} committed, {len(rejected)} insufficient funds, 0 errors, "
        f"reconcile ok; "
        f"{run.elapsed_s:.2f} s ({N / run.elapsed_s:.0f} req/s); "
        f"latency p50 {q[49]:.0f} ms, p95 {q[94]:.0f} ms, p99 {q[98]:.0f} ms; {ctx}"
    )


def _balances(conn: Conn, ids: list[int]) -> dict[int, int]:
    conn.rollback()
    rows = conn.execute(
        "SELECT id, balance_cents FROM accounts WHERE id = ANY(%s)", (ids,)
    ).fetchall()
    return {int(a): int(b) for a, b in rows}


def _ledger_reconcile(server: PgServer, workdir: Path) -> subprocess.CompletedProcess[str]:
    """The installed `ledger reconcile` command, run as an operator would run it.

    In an empty directory so a developer's .env cannot leak in.
    """
    ledger = Path(sysconfig.get_path("scripts")) / "ledger"
    env = {**os.environ, "LEDGER_DATABASE_URL": server.sqlalchemy_url("ledger_app")}
    return subprocess.run(  # noqa: S603 - our own console script, fixed arguments
        [ledger, "reconcile"], cwd=workdir, env=env, capture_output=True, text=True, timeout=120
    )
