"""Post-deploy smoke test: python3 scripts/smoke.py https://<app>.fly.dev

Creates two accounts, funds one from the system account, transfers between them,
retries the transfer with the same Idempotency-Key and checks that money moved once.
Standard library only, so it runs anywhere Python does. Exits 1 on the first failure.
"""

import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

SYSTEM_ACCOUNT_ID = 1
TIMEOUT_S = 30  # the first request may wake a stopped machine and a sleeping database


class SmokeError(Exception):
    pass


def call(
    base: str, method: str, path: str, body: Any = None, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], Any]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(  # noqa: S310 - base URL is ours, scheme checked in main()
        base + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # noqa: S310
            return resp.status, dict(resp.headers), json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), json.loads(err.read() or b"null")


def expect(what: str, ok: bool, detail: Any = "") -> None:
    if not ok:
        raise SmokeError(f"{what}: {detail}")
    print(f"ok  {what}")


def wait_until_ready(base: str) -> None:
    deadline = time.monotonic() + 120
    while True:
        try:
            status, _, _ = call(base, "GET", "/readyz")
            if status == 200:
                print("ok  /readyz")
                return
        except OSError:
            status = 0
        if time.monotonic() > deadline:
            raise SmokeError(f"/readyz not 200 after 120 s (last status {status})")
        time.sleep(3)


def run(base: str) -> None:
    wait_until_ready(base)
    run_id = uuid.uuid4().hex[:8]

    ids = []
    for name in ("alice", "bob"):
        status, _, acct = call(
            base, "POST", "/accounts", {"name": f"smoke-{run_id}-{name}", "currency": "USD"}
        )
        expect(f"create {name}", status == 201, (status, acct))
        ids.append(acct["id"])
    alice, bob = ids

    status, _, body = call(
        base,
        "POST",
        "/transfers",
        {"from_account_id": SYSTEM_ACCOUNT_ID, "to_account_id": alice, "amount_cents": 10_000},
        {"Idempotency-Key": f"smoke-{run_id}-fund"},
    )
    expect("fund alice", status == 201, (status, body))

    transfer = {"from_account_id": alice, "to_account_id": bob, "amount_cents": 2_500}
    key = {"Idempotency-Key": f"smoke-{run_id}-pay"}
    status, _, first = call(base, "POST", "/transfers", transfer, key)
    expect("transfer alice -> bob", status == 201, (status, first))
    status, headers, again = call(base, "POST", "/transfers", transfer, key)
    replayed = {k.lower(): v for k, v in headers.items()}.get("idempotent-replayed")
    expect("retry is a replay", status == 201 and replayed == "true", (status, headers))
    expect("replay returns the same transaction", again["id"] == first["id"], again)

    for account_id, want in ((alice, 7_500), (bob, 2_500)):
        status, _, bal = call(base, "GET", f"/accounts/{account_id}/balance")
        expect(
            f"balance of {account_id} is {want}",
            status == 200 and bal["balance_cents"] == want,
            bal,
        )


def main() -> int:
    if len(sys.argv) != 2 or not sys.argv[1].startswith(("http://", "https://")):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        run(sys.argv[1].rstrip("/"))
    except (SmokeError, OSError, KeyError, ValueError) as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return 1
    print("smoke test passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
