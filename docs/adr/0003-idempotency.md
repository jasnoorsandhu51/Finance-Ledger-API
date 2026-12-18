# ADR 0003: Idempotency keys for money-moving requests

- Status: accepted
- Date: 2026-12-16

## Context

A client that times out cannot tell whether its transfer happened. It must be able to
retry safely: the retry must not move money a second time, and must return the same
answer as the first attempt. Two copies of the same request can also arrive at the
same moment (a retry racing the original).

## Decision

- `POST /transfers` and `POST /transactions/{id}/reversals` **require** an `Idempotency-Key` header:
  1 to 255 visible ASCII characters (400 if missing or invalid). Keys are global
  (there is no auth yet; with auth they would be scoped per client).
- The request is identified by `sha256(method, path, canonical JSON of the validated
  body)`. Key order, whitespace and explicit defaults don't change it.
- In **one database transaction**:
  1. `pg_try_advisory_xact_lock(hashtextextended(key, 0))`. If not acquired, 409 at
     once: another request with this key is in flight.
  2. Look up the key. Same hash: replay the saved status and body with
     `Idempotent-Replayed: true`. Different hash: 422.
  3. Run the transfer.
  4. Insert the key row (key, hash, status, body, transaction id).
- **Only successes are stored.** A rejection (404, 422 insufficient funds, …) rolls
  back with everything else, so the same key can be retried after, say, funding the
  account.
- The key row is written in the same transaction as the entries, so there is no
  "money moved but key not recorded" state, nor the reverse.
- The `idempotency_keys` primary key is the backstop: if two requests with one key
  ever passed steps 1–2 together, the second INSERT fails and is reported as 409, and
  its transfer rolls back.
- Responses are rendered as canonical JSON (sorted keys, no whitespace), both the
  first time and on replay, so a replay is byte-identical even though JSONB does not
  preserve key order.
- Keys are kept for at least 24 hours. `ledger purge-idempotency-keys --older-than 24h`
  deletes older ones; a retry after that is treated as a new request.

## Consequences

- Exactly-once effect per key without a retry loop or SERIALIZABLE isolation.
- Advisory locks are transaction-scoped: released at COMMIT/ROLLBACK, never leaked
  on a pooled connection, and safe behind PgBouncer in transaction mode.
- A 64-bit hash collision between two different keys can only cause a spurious 409,
  never a double write: the lock only decides who waits, the key row decides what is
  written.
- Concurrent duplicates get 409 instead of waiting. The client retries and then
  receives the replay.
- The stored response is a snapshot: a replay returns the original outcome even if
  balances have changed since.
- Rejected attempts leave no trace in `idempotency_keys`; they are visible in logs
  (`transfer.rejected` with the key).
