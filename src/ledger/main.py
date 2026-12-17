from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import version
from typing import Any

from fastapi import FastAPI

from ledger.api import accounts, health, transactions, transfers
from ledger.config import Settings, get_settings
from ledger.db import Database
from ledger.errors import (
    UnhandledErrorMiddleware,
    fix_problem_media_types,
    install_error_handlers,
)
from ledger.logging import RequestIdMiddleware, configure_logging


class LedgerAPI(FastAPI):
    def openapi(self) -> dict[str, Any]:
        if self.openapi_schema is None:
            self.openapi_schema = fix_problem_media_types(super().openapi())
        return self.openapi_schema


def create_app(settings: Settings | None = None) -> FastAPI:
    """App factory. Run with `uvicorn ledger.main:create_app --factory`."""
    settings = settings or get_settings()
    configure_logging(settings)
    # Creating the engine does not connect; the pool opens connections on first use.
    db = Database.from_settings(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        db.engine.dispose()

    app = LedgerAPI(title="Ledger API", version=version("ledger"), lifespan=lifespan)
    app.state.db = db

    install_error_handlers(app)
    # add_middleware wraps from the inside out: the last one added is outermost.
    app.add_middleware(UnhandledErrorMiddleware)
    app.add_middleware(RequestIdMiddleware)

    app.include_router(health.router)
    app.include_router(accounts.router)
    app.include_router(transfers.router)
    app.include_router(transactions.router)
    return app
