"""A plain in-memory model of the ledger: what the API *should* answer, step by step.

No database, no locks, no SQL: dicts and ints. The state machine sends every request
to both the real API and this model and fails on the first disagreement.
"""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from ledger.services.idempotency import canonical_json

Leg = tuple[int, int]  # (account_id, amount_cents)


@dataclass
class Account:
    currency: str
    allow_overdraft: bool
    balance: int = 0


@dataclass
class Tx:
    kind: Literal["transfer", "reversal"]
    legs: tuple[Leg, ...]
    reversed: bool = False


@dataclass(frozen=True)
class Request:
    """One POST as the client sends it. Retrying = sending the same Request again."""

    key: str
    path: str
    body: Mapping[str, Any]

    @property
    def fingerprint(self) -> bytes:
        # What the server hashes: the *validated* body, where an absent description
        # and `"description": null` are the same request (both models default it).
        return self.path.encode() + b"\n" + canonical_json({"description": None, **self.body})


@dataclass(frozen=True)
class Expected:
    status: int
    slug: str | None = None  # problem type of an error
    replay: bytes | None = None  # a retry: the exact bytes of the first response
    legs: tuple[Leg, ...] = ()  # a new transaction: its entries
    kind: Literal["transfer", "reversal"] = "transfer"
    reverses_id: str | None = None


def _problem(status: int, slug: str) -> Expected:
    return Expected(status, slug=slug)


@dataclass
class Ledger:
    accounts: dict[int, Account] = field(default_factory=dict)
    txs: dict[str, Tx] = field(default_factory=dict)
    # Idempotency key -> (request fingerprint, response bytes). Successes only.
    saved: dict[str, tuple[bytes, bytes]] = field(default_factory=dict)

    # ------------------------------------------------------------ predict

    def expect(self, req: Request) -> Expected:
        # Steps 1-2 come first: a known key is answered before anything is validated.
        if req.key in self.saved:
            fingerprint, response = self.saved[req.key]
            if fingerprint == req.fingerprint:
                return Expected(201, replay=response)
            return _problem(422, "idempotency-key-reused")
        if req.path == "/transfers":
            return self._expect_transfer(req.body)
        tx_id = req.path.removeprefix("/transactions/").removesuffix("/reversals")
        return self._expect_reversal(tx_id)

    def _expect_transfer(self, body: Mapping[str, Any]) -> Expected:
        # Same order as services/transfers.py, since the first failing check wins.
        src_id, dst_id = body["from_account_id"], body["to_account_id"]
        amount = body["amount_cents"]
        if src_id == dst_id:
            return _problem(422, "same-account")
        if src_id not in self.accounts or dst_id not in self.accounts:
            return _problem(404, "account-not-found")
        src, dst = self.accounts[src_id], self.accounts[dst_id]
        if src.currency != dst.currency:
            return _problem(422, "currency-mismatch")
        if not src.allow_overdraft and src.balance < amount:
            return _problem(422, "insufficient-funds")
        return Expected(201, legs=((src_id, -amount), (dst_id, amount)))

    def _expect_reversal(self, tx_id: str) -> Expected:
        original = self.txs.get(tx_id)
        if original is None:
            return _problem(404, "transaction-not-found")
        if original.kind == "reversal":
            return _problem(422, "reversal-not-reversible")
        if original.reversed:
            return _problem(409, "transaction-already-reversed")
        legs = tuple((account_id, -amount) for account_id, amount in original.legs)
        for account_id, delta in _net(legs).items():
            account = self.accounts[account_id]
            if not account.allow_overdraft and account.balance + delta < 0:
                return _problem(422, "insufficient-funds")
        return Expected(201, legs=legs, kind="reversal", reverses_id=tx_id)

    # ------------------------------------------------------------ apply

    def commit(self, req: Request, expected: Expected, tx_id: str, response: bytes) -> None:
        """Record a new transaction the API confirmed (after checking it matches `expected`)."""
        for account_id, delta in expected.legs:
            self.accounts[account_id].balance += delta
        self.txs[tx_id] = Tx(expected.kind, expected.legs)
        if expected.reverses_id is not None:
            self.txs[expected.reverses_id].reversed = True
        self.saved[req.key] = (req.fingerprint, response)


def _net(legs: Sequence[Leg]) -> dict[int, int]:
    net: dict[int, int] = defaultdict(int)
    for account_id, delta in legs:
        net[account_id] += delta
    return net
