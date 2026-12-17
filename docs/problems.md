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

## same-account

**422.** A transfer's `from_account_id` and `to_account_id` are the same account.

## currency-mismatch

**422.** The two accounts of a transfer hold different currencies. Transfers never
convert currency.

## insufficient-funds

**422.** The source account does not allow overdraft and its balance is lower than
the amount. Nothing was written, so the same request can be retried once the
account has been funded.
