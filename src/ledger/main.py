from importlib.metadata import version

from fastapi import FastAPI

from ledger.api import health
from ledger.config import Settings, get_settings
from ledger.logging import RequestIdMiddleware, configure_logging


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)

    app = FastAPI(title="Ledger API", version=version("ledger"))
    app.add_middleware(RequestIdMiddleware)
    app.include_router(health.router)
    return app


app = create_app()
