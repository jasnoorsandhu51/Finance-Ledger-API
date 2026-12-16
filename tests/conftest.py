from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from ledger.config import Settings
from ledger.main import create_app


@pytest.fixture
def settings() -> Settings:
    # Explicit values so a developer's local .env cannot change test behaviour.
    return Settings(log_level="INFO", log_json=True)


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as c:
        yield c
