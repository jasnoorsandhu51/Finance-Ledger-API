import json
import logging

import pytest
from fastapi.testclient import TestClient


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
