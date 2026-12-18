# ADR 0002: Entries are the source of truth; the balance is a cached projection

- Status: accepted
- Date: 2026-12-16

## Context

An account's balance can be computed as `SUM(entries.amount_cents)`. That is always
correct, but it costs O(entries) per read, and the overdraft check would need it on
every transfer, inside the lock. A stored balance is O(1) but can drift from the
entries if any code path forgets to update it.

The ledger's invariants (balanced transactions, append-only history, no illegal
overdraft) must survive bugs in application code, a mistaken manual query, and future
code paths nobody has written yet.

## Decision

- **`entries` is the source of truth.** Every movement of money is an immutable
  entry. A transaction's entries must sum to zero.
- **`accounts.balance_cents` is a cached projection**, updated in the same database
  transaction as the entries it summarizes, while the account row is locked. Reads and
  the overdraft check use it. `ledger reconcile` recomputes every balance from the
  entries in one read-only snapshot and exits 1, naming the account, on any difference.
- **Invariants are enforced in Postgres as well as in code**, each by the cheapest
  mechanism that can enforce it:
  - `CHECK (allow_overdraft OR balance_cents >= 0)`: no illegal overdraft.
  - A `DEFERRABLE INITIALLY DEFERRED` constraint trigger: at commit, each
    transaction's entries sum to zero and number at least two.
  - A statement-level `BEFORE UPDATE OR DELETE` trigger: entries and transactions are
    append-only, even for the table owner.
  - Grants: the API's role (`ledger_app`) may insert, read, and update only
    `accounts.balance_cents`. It may insert accounts only with `name`, `currency` and
    `allow_overdraft`, so a new account always starts at zero.

## Consequences

- Balance reads and overdraft checks are O(1).
- The cache can be wrong only if a code path updates entries without the balance (or
  the reverse) in one transaction. The transfer service is the single write path,
  and reconciliation detects any drift.
- The DB rejects a buggy write instead of storing it, so a bug becomes a 500 rather
  than corrupted money. Tests prove each DB rule with raw SQL, bypassing the app.
- Corrections are reversals (new transactions), never edits. Fixing bad data by hand
  means posting a compensating transaction, which keeps the audit trail intact.
- The balance check runs one `SUM` per inserted entry at commit. That is two indexed
  lookups per transfer, which is negligible.
