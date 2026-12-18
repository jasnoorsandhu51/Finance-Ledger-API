"""Stateful property test: random sequences of API calls, checked against a model.

Hypothesis picks a sequence of rules (create an account, fund it, transfer, retry,
reuse a key, reverse ...). Each request goes to the real API (TestClient, real
Postgres) and to the in-memory model in model.py; their answers must match. After
every step the database is checked against the model and against the ledger's
invariants. On a failure Hypothesis shrinks the sequence to the shortest one that
still fails and prints it as code.
"""

import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    MultipleResults,
    RuleBasedStateMachine,
    initialize,
    invariant,
    multiple,
    precondition,
    rule,
    run_state_machine_as_test,
)

from ledger.db import Database
from ledger.services import reconciliation
from ledger.services.idempotency import REPLAYED_HEADER
from tests.http import SYSTEM_ACCOUNT_ID, assert_problem
from tests.pg import Conn, PgServer, reset_db, snapshot
from tests.property import strategies as s
from tests.property.model import Account, Ledger, Request

UNKNOWN_ACCOUNT_ID = 2**63 - 1  # valid as an id, never created in a run this short


@dataclass(frozen=True)
class Env:
    """What every run shares: the app, a checking connection, and a way to start over."""

    client: TestClient
    conn: Conn  # ledger_owner: sees everything, used only to read
    db: Database  # for `ledger reconcile`'s checks (ledger_app, read-only snapshot)
    reset: Callable[[], None]
    seeded: Sequence[Mapping[str, Any]]
    # Responses seen, over every example: shows the runs reach every outcome (-s).
    outcomes: Counter[str] = field(default_factory=Counter)


def _has_two_accounts(machine: "LedgerMachine") -> bool:
    return len(machine.ledger.accounts) >= 2


class LedgerMachine(RuleBasedStateMachine):
    transactions = Bundle[str]("transactions")

    def __init__(self, env: Env) -> None:
        super().__init__()
        env.reset()  # every example starts from the just-migrated database
        self.env = env
        self.ledger = Ledger()
        self.sent: list[Request] = []

    # ------------------------------------------------------------ rules

    @initialize()
    def seeded_accounts(self) -> None:
        for row in self.env.seeded:
            self.ledger.accounts[row["id"]] = Account(row["currency"], row["allow_overdraft"])

    @rule(spec=s.account_specs)
    def create_account(self, spec: s.AccountSpec) -> None:
        resp = self.env.client.post(
            "/accounts",
            json={
                "name": spec.name,
                "currency": spec.currency,
                "allow_overdraft": spec.allow_overdraft,
            },
        )
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["name"] == spec.name.strip()
        assert body["balance_cents"] == 0
        self.ledger.accounts[body["id"]] = Account(spec.currency, spec.allow_overdraft)

    @precondition(_has_two_accounts)
    @rule(target=transactions, data=st.data(), amount=st.integers(1, 100_000), key=s.keys)
    def fund(self, data: st.DataObject, amount: int, key: str) -> MultipleResults[str]:
        """Money enters the ledger only from the system account."""
        (dst,) = self._draw_accounts(data, 1, exclude=SYSTEM_ACCOUNT_ID)
        return self._send(_transfer(key, SYSTEM_ACCOUNT_ID, dst, amount, None))

    @precondition(_has_two_accounts)
    @rule(
        target=transactions,
        data=st.data(),
        amount=s.amount_specs,
        description=s.descriptions,
        key=s.keys,
    )
    def transfer(
        self,
        data: st.DataObject,
        amount: int | s.RelativeAmount,
        description: str | None,
        key: str,
    ) -> MultipleResults[str]:
        src, dst = self._draw_accounts(data, 2)
        value = s.resolve_amount(amount, self.ledger.accounts[src].balance)
        return self._send(_transfer(key, src, dst, value, description))

    @precondition(lambda self: self._spendable())
    @rule(
        target=transactions,
        data=st.data(),
        edge=st.sampled_from(["balance", "balance+1"]),
        key=s.keys,
    )
    def spend_whole_balance(
        self, data: st.DataObject, edge: s.RelativeAmount, key: str
    ) -> MultipleResults[str]:
        """Exactly the balance (must succeed) or one cent more (must fail), from an account
        that may not overdraw. A random transfer rarely gets here: it also needs money in
        the source and a destination in the same currency, or another check answers first.
        """
        src, dst = data.draw(st.sampled_from(self._spendable()), label="from, to")
        value = s.resolve_amount(edge, self.ledger.accounts[src].balance)
        return self._send(_transfer(key, src, dst, value, None))

    @rule(target=transactions, tx=transactions, description=s.descriptions, key=s.keys)
    def reverse(self, tx: str, description: str | None, key: str) -> MultipleResults[str]:
        return self._send(_reversal(key, tx, description))

    @rule(
        target=transactions,
        data=st.data(),
        case=st.sampled_from(["same-account", "unknown-from", "unknown-to", "unknown-tx"]),
        key=s.keys,
    )
    def invalid_request(self, data: st.DataObject, case: str, key: str) -> MultipleResults[str]:
        """Requests that are well-formed but name the wrong things."""
        (account,) = self._draw_accounts(data, 1)
        match case:
            case "same-account":
                req = _transfer(key, account, account, 1, None)
            case "unknown-from":
                req = _transfer(key, UNKNOWN_ACCOUNT_ID, account, 1, None)
            case "unknown-to":
                req = _transfer(key, account, UNKNOWN_ACCOUNT_ID, 1, None)
            case _:
                req = _reversal(key, str(data.draw(st.uuids(), label="tx")), None)
        return self._send(req)

    @precondition(lambda self: self.sent)
    @rule(target=transactions, data=st.data())
    def retry(self, data: st.DataObject) -> MultipleResults[str]:
        """Send an earlier request again, unchanged: a client retrying after a timeout."""
        return self._send(data.draw(st.sampled_from(self.sent), label="retried"))

    @precondition(lambda self: self.sent and _has_two_accounts(self))
    @rule(
        target=transactions,
        data=st.data(),
        amount=st.integers(1, 100_000),
        description=s.descriptions,
    )
    def reuse_key(
        self, data: st.DataObject, amount: int, description: str | None
    ) -> MultipleResults[str]:
        """Send a new body under an earlier request's key: a client bug."""
        earlier = data.draw(st.sampled_from(self.sent), label="key from")
        (dst,) = self._draw_accounts(data, 1, exclude=SYSTEM_ACCOUNT_ID)
        return self._send(_transfer(earlier.key, SYSTEM_ACCOUNT_ID, dst, amount, description))

    # ------------------------------------------------------------ invariants

    @invariant()
    def database_matches_model(self) -> None:
        db = snapshot(self.env.conn)
        model = self.ledger
        assert db["balances"] == {i: a.balance for i, a in model.accounts.items()}
        assert db["transactions"] == len(model.txs)
        assert db["entries"] == sum(len(tx.legs) for tx in model.txs.values())
        assert db["idempotency_keys"] == len(model.saved)  # failures leave no key behind
        for account_id, balance in db["balances"].items():
            assert model.accounts[account_id].allow_overdraft or balance >= 0

    @invariant()
    def ledger_reconciles(self) -> None:
        # Every cached balance = SUM(its entries), every transaction sums to 0, and the
        # whole ledger sums to 0. Checked from entries alone, independent of the model.
        report = reconciliation.run(self.env.db)
        assert report.ok, report

    def teardown(self) -> None:
        # End the checking connection's read transaction: it holds a lock that the
        # next example's TRUNCATE would wait on forever.
        self.env.conn.rollback()

    # ------------------------------------------------------------ helpers

    def _spendable(self) -> list[tuple[int, int]]:
        """(from, to) pairs where only the funds check can decide the transfer."""
        accounts = self.ledger.accounts
        return [
            (src, dst)
            for src, a in sorted(accounts.items())
            if not a.allow_overdraft and a.balance > 0
            for dst, b in sorted(accounts.items())
            if dst != src and b.currency == a.currency
        ]

    def _draw_accounts(
        self, data: st.DataObject, n: int, *, exclude: int | None = None
    ) -> list[int]:
        """`n` distinct existing accounts."""
        ids = sorted(i for i in self.ledger.accounts if i != exclude)
        return data.draw(st.lists(st.sampled_from(ids), min_size=n, max_size=n, unique=True))

    def _send(self, req: Request) -> MultipleResults[str]:
        expected = self.ledger.expect(req)
        resp = self.env.client.post(req.path, json=req.body, headers={"Idempotency-Key": req.key})
        self.sent.append(req)
        kind = "transfer" if req.path == "/transfers" else "reversal"
        outcome = "replay" if expected.replay else (expected.slug or "committed")
        self.env.outcomes[f"{kind} {outcome}"] += 1

        if expected.slug is not None:
            assert_problem(resp, expected.status, expected.slug)
            return multiple()
        assert resp.status_code == 201, resp.text
        if expected.replay is not None:
            assert resp.headers.get(REPLAYED_HEADER) == "true"
            assert resp.content == expected.replay  # byte-identical replay
            return multiple()

        assert REPLAYED_HEADER not in resp.headers
        body = resp.json()
        assert body["kind"] == expected.kind
        assert body["reverses_id"] == expected.reverses_id
        assert body["description"] == req.body.get("description")
        legs = sorted((e["account_id"], e["amount_cents"]) for e in body["entries"])
        assert legs == sorted(expected.legs)
        self.ledger.commit(req, expected, body["id"], resp.content)
        return multiple(body["id"])


def _transfer(key: str, src: int, dst: int, amount: int, description: str | None) -> Request:
    body: dict[str, Any] = {"from_account_id": src, "to_account_id": dst, "amount_cents": amount}
    if description is not None:
        body["description"] = description
    return Request(key, "/transfers", body)


def _reversal(key: str, tx_id: str, description: str | None) -> Request:
    body = {} if description is None else {"description": description}
    return Request(key, f"/transactions/{uuid.UUID(tx_id)}/reversals", body)


@pytest.mark.slow
def test_ledger_behaves_like_its_model(
    client: TestClient,
    owner_conn: Conn,
    db: Database,
    pg_server: PgServer,
    seeded_accounts: list[dict[str, Any]],
) -> None:
    env = Env(
        client=client,
        conn=owner_conn,
        db=db,
        reset=lambda: reset_db(pg_server, seeded_accounts),
        seeded=seeded_accounts,
    )

    class LedgerMachineForThisTest(LedgerMachine):  # Hypothesis creates machines by class
        def __init__(self) -> None:
            super().__init__(env)

    run_state_machine_as_test(LedgerMachineForThisTest)
    print("\nresponses:", ", ".join(f"{k}: {n}" for k, n in sorted(env.outcomes.items())))
