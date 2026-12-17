"""A real uvicorn server for the concurrency suite: full HTTP stack, separate processes."""

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from tests.pg import PgServer

# Two worker processes: if correctness relied on anything in Python memory (a lock, a
# cache), two processes would break it. Only Postgres is shared between them.
WORKERS = int(os.environ.get("LEDGER_TEST_SERVER_WORKERS", "2"))


@dataclass(frozen=True)
class LiveServer:
    base_url: str
    log_path: Path

    def log_offset(self) -> int:
        return self.log_path.stat().st_size

    def errors_since(self, offset: int) -> list[dict[str, Any]]:
        """Log records at level error (unhandled exceptions, i.e. 500s) after `offset`."""
        with self.log_path.open("rb") as f:
            f.seek(offset)
            lines = f.read().decode(errors="replace").splitlines()
        records = []
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                record = {"level": "error", "raw": line} if "Traceback" in line else None
            if isinstance(record, dict) and record.get("level") in {"error", "critical"}:
                records.append(record)
        return records


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


@pytest.fixture(scope="session")
def live_server(
    pg_server: PgServer,
    seeded_accounts: list[dict[str, Any]],
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[LiveServer]:
    """`uvicorn ledger.main:create_app --factory`, connected as ledger_app.

    Session-scoped: it holds no state of its own, so per-test TRUNCATE (clean_db) is
    enough. Runs in an empty directory so a developer's .env cannot leak in.
    """
    workdir = tmp_path_factory.mktemp("server")
    log_path = workdir / "server.log"
    port = _free_port()
    env = {
        **os.environ,
        "LEDGER_DATABASE_URL": pg_server.sqlalchemy_url("ledger_app"),
        "LEDGER_LOG_LEVEL": "INFO",
        "LEDGER_LOG_JSON": "true",
    }
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "ledger.main:create_app",
        "--factory",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--workers",
        str(WORKERS),
        "--no-access-log",  # the app logs every request itself
    ]
    with log_path.open("wb") as log:
        proc = subprocess.Popen(cmd, cwd=workdir, env=env, stdout=log, stderr=subprocess.STDOUT)  # noqa: S603
    server = LiveServer(base_url=f"http://127.0.0.1:{port}", log_path=log_path)
    try:
        _wait_until_ready(server, proc)
        yield server
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _wait_until_ready(server: LiveServer, proc: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            pytest.fail(f"server exited early:\n{server.log_path.read_text()}")
        try:
            # The supervisor binds the socket before starting workers, so once this
            # answers, later connections just queue until a worker accepts them.
            if httpx.get(server.base_url + "/healthz", timeout=1).status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    pytest.fail(f"server not ready after 30 s:\n{server.log_path.read_text()}")
