"""Every error response is RFC 9457 `application/problem+json`.

Three sources of errors, one format:
  * domain errors (`ProblemError` subclasses) raised by services,
  * framework errors (request validation, unknown route, wrong method),
  * anything unexpected, turned into a 500 by `UnhandledErrorMiddleware`.
"""

from collections.abc import Mapping
from http import HTTPStatus
from typing import Any, ClassVar, cast
from uuid import UUID

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

PROBLEM_JSON = "application/problem+json"
# A `type` is a stable identifier clients can branch on; this one also resolves to docs.
PROBLEM_TYPE_BASE = (
    "https://github.com/jasnoorsandhu51/Finance-Ledger-API/blob/main/docs/problems.md#"
)
# RFC 9457: "about:blank" means the problem has no meaning beyond its HTTP status.
BLANK_TYPE = "about:blank"

_log = structlog.stdlib.get_logger("ledger.errors")


class Problem(BaseModel):
    """RFC 9457 problem details (documented in OpenAPI for every error response)."""

    type: str
    title: str
    status: int
    detail: str | None = None
    instance: str | None = None


class ValidationIssue(BaseModel):
    loc: list[str | int]
    msg: str
    type: str


class ValidationProblem(Problem):
    errors: list[ValidationIssue] = Field(default_factory=list)


# ---------------------------------------------------------------- domain errors


class ProblemError(Exception):
    """Base for errors the API reports to clients. Subclasses fix status, slug and title."""

    status: ClassVar[int]
    slug: ClassVar[str]
    title: ClassVar[str]
    headers: ClassVar[Mapping[str, str]] = {}

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class AccountNotFoundError(ProblemError):
    status = 404
    slug = "account-not-found"
    title = "Account not found"

    def __init__(self, account_id: int) -> None:
        super().__init__(f"Account {account_id} does not exist.")


class TransactionNotFoundError(ProblemError):
    status = 404
    slug = "transaction-not-found"
    title = "Transaction not found"

    def __init__(self, transaction_id: UUID) -> None:
        super().__init__(f"Transaction {transaction_id} does not exist.")


class SameAccountError(ProblemError):
    status = 422
    slug = "same-account"
    title = "Source and destination are the same account"

    def __init__(self, account_id: int) -> None:
        super().__init__(f"Cannot transfer from account {account_id} to itself.")


class CurrencyMismatchError(ProblemError):
    status = 422
    slug = "currency-mismatch"
    title = "Accounts have different currencies"

    def __init__(self, from_currency: str, to_currency: str) -> None:
        super().__init__(
            f"Cannot transfer from a {from_currency} account to a {to_currency} account."
        )


class InsufficientFundsError(ProblemError):
    status = 422
    slug = "insufficient-funds"
    title = "Insufficient funds"

    def __init__(self, account_id: int, operation: str = "transfer") -> None:
        super().__init__(f"Account {account_id} does not have enough funds for this {operation}.")


class TransactionAlreadyReversedError(ProblemError):
    status = 409
    slug = "transaction-already-reversed"
    title = "Transaction already reversed"

    def __init__(self, transaction_id: UUID) -> None:
        super().__init__(f"Transaction {transaction_id} has already been reversed.")


class ReversalNotReversibleError(ProblemError):
    status = 422
    slug = "reversal-not-reversible"
    title = "A reversal cannot be reversed"

    def __init__(self, transaction_id: UUID) -> None:
        super().__init__(
            f"Transaction {transaction_id} is a reversal. "
            "To redo the original, post a new transfer."
        )


class InvalidCursorError(ProblemError):
    status = 400
    slug = "invalid-cursor"
    title = "Invalid pagination cursor"

    def __init__(self) -> None:
        super().__init__("`cursor` must be a `next_cursor` value returned by this endpoint.")


class IdempotencyKeyRequiredError(ProblemError):
    status = 400
    slug = "idempotency-key-required"
    title = "Idempotency-Key header required"

    def __init__(self) -> None:
        super().__init__("Send an Idempotency-Key header, unique per logical request.")


class InvalidIdempotencyKeyError(ProblemError):
    status = 400
    slug = "idempotency-key-invalid"
    title = "Invalid Idempotency-Key header"

    def __init__(self) -> None:
        super().__init__("Idempotency-Key must be 1 to 255 visible ASCII characters.")


class IdempotencyKeyInUseError(ProblemError):
    status = 409
    slug = "idempotency-key-in-use"
    title = "A request with this Idempotency-Key is in progress"

    def __init__(self) -> None:
        super().__init__("Another request with this Idempotency-Key is being processed. Retry.")


class IdempotencyKeyReusedError(ProblemError):
    status = 422
    slug = "idempotency-key-reused"
    title = "Idempotency-Key reused with a different request"

    def __init__(self) -> None:
        super().__init__(
            "This Idempotency-Key was already used for a different request. Use a new key."
        )


class LockTimeoutError(ProblemError):
    status = 503
    slug = "lock-timeout"
    title = "Resource busy"
    # Lock waits are short-lived contention; a client can try again almost at once.
    headers: ClassVar[Mapping[str, str]] = {"Retry-After": "1"}

    def __init__(self) -> None:
        super().__init__("An account involved is busy with another request. Retry shortly.")


class DatabaseUnavailableError(ProblemError):
    status = 503
    slug = "database-unavailable"
    title = "Database unavailable"

    def __init__(self) -> None:
        super().__init__("The database is not reachable.")


# ---------------------------------------------------------------- responses


def problem_response(problem: Problem, headers: Mapping[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        problem.model_dump(exclude_none=True),
        status_code=problem.status,
        media_type=PROBLEM_JSON,
        headers=headers,
    )


def blank_problem(status: int, path: str, detail: str | None = None) -> Problem:
    return Problem(
        type=BLANK_TYPE,
        title=HTTPStatus(status).phrase,
        status=status,
        detail=detail,
        instance=path,
    )


def problem_responses(*statuses: int) -> dict[int | str, dict[str, Any]]:
    """OpenAPI `responses=` entry documenting problem+json for the given statuses.

    Listing 422 here also replaces FastAPI's default 422 schema, which we never return.
    """
    return {
        s: {
            "model": ValidationProblem if s == 422 else Problem,
            "content": {PROBLEM_JSON: {}},
            "description": HTTPStatus(s).phrase,
        }
        for s in statuses
    }


def fix_problem_media_types(spec: dict[str, Any]) -> dict[str, Any]:
    """Move problem schemas from `application/json` to `application/problem+json`.

    FastAPI files an extra response's `model` under the route's media type
    (application/json); for documented problem responses that would be wrong.
    """
    for operations in spec.get("paths", {}).values():
        for operation in operations.values():
            for response in operation.get("responses", {}).values():
                content = response.get("content", {})
                if PROBLEM_JSON in content and "application/json" in content:
                    content[PROBLEM_JSON] = content.pop("application/json")
    return spec


# ---------------------------------------------------------------- handlers


# Starlette types every handler as taking `Exception`; each is registered for one class.


async def _handle_problem_error(request: Request, exc: Exception) -> JSONResponse:
    exc = cast(ProblemError, exc)
    return problem_response(
        Problem(
            type=PROBLEM_TYPE_BASE + exc.slug,
            title=exc.title,
            status=exc.status,
            detail=exc.detail,
            instance=request.url.path,
        ),
        headers=exc.headers,
    )


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    exc = cast(RequestValidationError, exc)
    # Only loc/msg/type: pydantic's `input` would echo the request back (it may hold
    # secrets) and `ctx` can contain objects that are not JSON-serialisable.
    issues = [
        ValidationIssue(loc=list(e["loc"]), msg=e["msg"], type=e["type"]) for e in exc.errors()
    ]
    return problem_response(
        ValidationProblem(
            type=PROBLEM_TYPE_BASE + "validation-error",
            title="Request validation failed",
            status=422,
            detail="The request is malformed; see `errors`.",
            instance=request.url.path,
            errors=issues,
        )
    )


async def _handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    exc = cast(StarletteHTTPException, exc)
    # Starlette's default detail is just the status phrase again; drop it then.
    detail = None if exc.detail == HTTPStatus(exc.status_code).phrase else exc.detail
    return problem_response(
        blank_problem(exc.status_code, request.url.path, detail),
        headers=exc.headers,  # e.g. `Allow` on 405
    )


class UnhandledErrorMiddleware:
    """Turns an unexpected exception into a logged 500 problem response.

    It sits inside RequestIdMiddleware, so the 500 still carries X-Request-ID and its
    log line. (An `Exception` handler would run in Starlette's outermost middleware,
    outside ours, and the response would lose the request id.)
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def send_tracking(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, send_tracking)
        except Exception as exc:
            # The exception object, not exc_info=True, so the record stays complete
            # even if it is formatted after this block has exited.
            _log.error("request.unhandled_exception", exc_info=exc)
            if started:  # Headers are already sent; nothing valid can be sent now.
                raise
            response = problem_response(blank_problem(500, scope["path"]))
            await response(scope, receive, send)


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ProblemError, _handle_problem_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
