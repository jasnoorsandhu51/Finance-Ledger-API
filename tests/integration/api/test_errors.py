"""Errors that do not come from a domain rule are problem+json too."""

import json
import logging
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from ledger.config import Settings
from ledger.errors import PROBLEM_JSON
from ledger.main import create_app


def test_unknown_route_is_404_problem(client: TestClient) -> None:
    resp = client.get("/nope")
    assert resp.status_code == 404
    assert resp.headers["content-type"] == PROBLEM_JSON
    assert resp.json() == {
        "type": "about:blank",
        "title": "Not Found",
        "status": 404,
        "instance": "/nope",
    }


def test_wrong_method_is_405_problem_with_allow_header(client: TestClient) -> None:
    resp = client.delete("/accounts/1")
    assert resp.status_code == 405
    assert resp.headers["content-type"] == PROBLEM_JSON
    assert resp.headers["allow"] == "GET"
    assert resp.json()["title"] == "Method Not Allowed"


@pytest.fixture
def boom_client(settings: Settings) -> Iterator[TestClient]:
    """An app with one route that crashes.

    Built in a fixture, not the test body: create_app() resets the root log handlers,
    which would remove the handler caplog adds for the test call.
    """
    app = create_app(settings)

    def boom() -> None:
        raise RuntimeError("secret internal detail")

    app.add_api_route("/boom", boom)
    with TestClient(app) as client:
        yield client


def test_unexpected_exception_is_500_problem_with_request_id(
    boom_client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    resp = boom_client.get("/boom", headers={"X-Request-ID": "trace-500"})

    assert resp.status_code == 500
    assert resp.headers["content-type"] == PROBLEM_JSON
    assert resp.headers["X-Request-ID"] == "trace-500"
    assert resp.json() == {
        "type": "about:blank",
        "title": "Internal Server Error",
        "status": 500,
        "instance": "/boom",
    }
    assert "secret" not in resp.text  # internals stay in the logs

    formatter = logging.getLogger().handlers[0].formatter
    assert formatter is not None
    logged = [
        json.loads(formatter.format(r)) for r in caplog.records if r.name.startswith("ledger")
    ]
    events = {r["event"]: r for r in logged}
    assert events["request.unhandled_exception"]["request_id"] == "trace-500"
    exception = events["request.unhandled_exception"]["exception"][0]
    assert exception["exc_value"] == "secret internal detail"
    # Frame locals are never logged: they can hold request bodies or credentials.
    assert all(frame.get("locals") is None for frame in exception["frames"])
    assert events["request.completed"]["status"] == 500


def test_openapi_documents_typed_schemas_and_problem_responses(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    schemas = spec["components"]["schemas"]

    create = schemas["AccountCreate"]
    assert create["additionalProperties"] is False
    assert create["properties"]["currency"]["pattern"] == "^[A-Z]{3}$"
    assert set(schemas["Account"]["required"]) >= {"id", "balance_cents", "currency"}

    get_responses = spec["paths"]["/accounts/{account_id}"]["get"]["responses"]
    assert set(get_responses["404"]["content"]) == {PROBLEM_JSON}
    assert set(get_responses["422"]["content"]) == {PROBLEM_JSON}
    # FastAPI's default validation schema is replaced, since it is never returned.
    assert "HTTPValidationError" not in schemas
