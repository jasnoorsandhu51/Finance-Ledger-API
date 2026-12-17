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
