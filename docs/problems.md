# Problem types

Every error response is [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457)
`application/problem+json`:

```json
{
  "type": "https://github.com/jasnoorsandhu51/Finance-Ledger-API/blob/main/docs/problems.md#account-not-found",
  "title": "Account not found",
  "status": 404,
  "detail": "Account 42 does not exist.",
  "instance": "/accounts/42"
}
```

Clients should branch on `type`, which is stable. `title` is a fixed summary of the
type; `detail` explains this occurrence and may change wording. Responses also carry
an `X-Request-ID` header to quote when reporting a problem.

Errors with no meaning beyond their HTTP status (unknown route, wrong method,
internal error) use `"type": "about:blank"` and the status phrase as `title`.

## validation-error

**422.** The request body, path or query parameters are malformed: a missing or
unknown field, a wrong JSON type (`"100"` or `100.0` where an integer is required),
a value out of range, or invalid JSON. The `errors` array lists each problem:

```json
"errors": [{"loc": ["body", "balance_cents"], "msg": "Extra inputs are not permitted", "type": "extra_forbidden"}]
```

The submitted values are not echoed back.

## account-not-found

**404.** No account has the given id.

## transaction-not-found

**404.** No transaction has the given id.

## transaction-already-reversed

**409.** The transaction has already been reversed (by a request with a different
`Idempotency-Key`). A transaction can be reversed only once. Retrying the *original*
reversal request with its own key returns that reversal again.

## reversal-not-reversible

**422.** The transaction is itself a reversal. Reversals cannot be reversed; to redo
the original movement, post a new transfer.

## invalid-cursor

**400.** The `cursor` query parameter is not a `next_cursor` value this API returned.
Cursors are opaque: pass them back unchanged, never build or edit one.

## same-account

**422.** A transfer's `from_account_id` and `to_account_id` are the same account.

## currency-mismatch

**422.** The two accounts of a transfer hold different currencies. Transfers never
convert currency.

## insufficient-funds

**422.** The source account does not allow overdraft and its balance is lower than
the amount. For a reversal: an account that does not allow overdraft would go
negative (it has spent the money the reversal would take back). Nothing was written,
so the same request can be retried once the account has been funded.

## idempotency-key-required

**400.** `POST /transfers` or `POST /transactions/{id}/reversals` was sent without an
`Idempotency-Key` header. Generate a
unique key (e.g. a UUID) per logical request and reuse it for every retry of that request.

## idempotency-key-invalid

**400.** The `Idempotency-Key` header is empty, longer than 255 characters, or
contains characters other than visible ASCII.

## idempotency-key-in-use

**409.** Another request with the same key is being processed right now. Retry
shortly: once it finishes, the retry gets its saved response.

## idempotency-key-reused

**422.** The key was already used for a request with a different body (or a
different endpoint). Nothing was written. Use a new key for a new request.

## lock-timeout

**503**, with `Retry-After: 1`. An account the request needs was locked by other
requests for longer than the server's lock timeout (5 s by default). Nothing was
written and the `Idempotency-Key` was not used up, so retry the same request with
the same key.

## database-unavailable

**503**, from `GET /readyz` only. The server is running but cannot reach its database,
so it should not receive traffic until the check passes again.
