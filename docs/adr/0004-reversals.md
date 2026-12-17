# ADR 0004: Reversals

- Status: accepted
- Date: 2026-12-16

## Context

Ledger history is append-only (ADR 0002): no UPDATE or DELETE on `transactions` or
`entries`, enforced by triggers and grants. A wrong transfer still has to be undone,
and the undo must keep every invariant: balanced entries, no illegal overdraft, a
ledger that sums to zero, and safe retries.

## Decision

- `POST /transactions/{id}/reversals` posts a **new** transaction with
  `kind = 'reversal'`, `reverses_id = id`, and one entry per original entry with the
  amount negated. The original is untouched. An optional `description` records why.
- **Whole transactions only.** No partial reversals; a partial refund is a new transfer.
- **Once.** `UNIQUE (reverses_id)` in the schema; the code checks first and answers
  409 `transaction-already-reversed`. A unique violation on that constraint is also
  mapped to 409, as the backstop.
- **A reversal cannot be reversed** (422 `reversal-not-reversible`). Reversing a
  reversal would re-apply the original under a confusing name; a new transfer says
  what happened.
- **Overdraft rules apply.** If an account that may not overdraw has already spent the
  money, the reversal is rejected with 422 `insufficient-funds`. The ledger does not
  claw money back into a negative balance.
- **Same write path as a transfer.** Lock every affected account in ascending id order,
  then check "already reversed" and funds against the locked rows, then write through
  the shared `write_transaction`. Checking after the lock matters: a concurrent reversal
  of the same transaction locks the same accounts, so by the time the check runs it
  has either committed (and is visible under READ COMMITTED) or not started.
- **Idempotent** exactly like transfers (ADR 0003): `Idempotency-Key` required; the hash
  covers the path with the canonical transaction UUID, so a key can't be replayed
  against another transaction or endpoint.

## Consequences

- Every correction is visible in history: an account's entries show the original and
  its reversal, and both transactions link through `reverses_id`.
- Two reversals of one transaction with different keys: the first wins (201), the
  second gets 409. Same key: the second gets the replay (or 409 while in flight).
- A reversal can fail for lack of funds long after the transfer. That is deliberate:
  the alternative (allowing it to overdraw) would break the overdraft invariant.
- The database guarantees a reversal is balanced and happens once, but not that its
  entries mirror the original's. That rule lives in the code and its tests. A trigger
  could enforce it later if other writers appear.
