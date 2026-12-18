import json
import logging
import socket
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from ledger.config import Settings
from ledger.main import create_app
from tests.http import assert_problem


def test_healthz_ok(client: TestClient) -> None:
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_generates_request_id_when_absent(client: TestClient) -> None:
    rid = client.get("/healthz").headers["X-Request-ID"]
    assert len(rid) == 32


def test_echoes_valid_incoming_request_id(client: TestClient) -> None:
    resp = client.get("/healthz", headers={"X-Request-ID": "trace-42"})
    assert resp.headers["X-Request-ID"] == "trace-42"


def test_replaces_unsafe_incoming_request_id(client: TestClient) -> None:
    resp = client.get("/healthz", headers={"X-Request-ID": "x" * 500})
    assert resp.headers["X-Request-ID"] != "x" * 500


def test_one_json_log_line_per_request(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    resp = client.get("/healthz", headers={"X-Request-ID": "trace-99"})

    # Render each record with the formatter the app installed on the root handler,
    # i.e. exactly the bytes that would reach stdout.
    formatter = logging.getLogger().handlers[0].formatter
    assert formatter is not None
    # The in-process test client logs its own request via httpx; that is not server output.
    server = [r for r in caplog.records if not r.name.startswith("httpx")]
    assert len(server) == 1

    record = json.loads(formatter.format(server[0]))
    assert record["event"] == "request.completed"
    assert record["request_id"] == "trace-99" == resp.headers["X-Request-ID"]
    assert record["method"] == "GET"
    assert record["path"] == "/healthz"
    assert record["status"] == 200
    assert record["level"] == "info"
    assert isinstance(record["duration_ms"], float)


# ---------------------------------------------------------------- readiness


def test_readyz_ok_when_the_database_answers(client: TestClient) -> None:
    resp = client.get("/readyz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


@pytest.fixture
def client_without_db(settings: Settings) -> Iterator[TestClient]:
    """The app pointed at a port nothing listens on (built here; see test_errors.boom_client)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    url = f"postgresql+psycopg://ledger_app:x@127.0.0.1:{port}/ledger"
    app = create_app(settings.model_copy(update={"database_url": SecretStr(url)}))
    with TestClient(app) as c:
        yield c


def test_readyz_is_503_problem_when_the_database_is_unreachable(
    client_without_db: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    assert client_without_db.get("/healthz").status_code == 200  # alive, just not ready

    resp = client_without_db.get("/readyz")

    body = assert_problem(resp, 503, "database-unavailable")
    assert "127.0.0.1" not in resp.text  # no connection details leak to the client
    assert body["instance"] == "/readyz"
    [warning] = [r for r in caplog.records if r.name == "ledger.health"]
    assert warning.levelno == logging.WARNING
