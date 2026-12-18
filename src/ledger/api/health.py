from typing import Literal

import structlog
from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from ledger.api.deps import DatabaseDep
from ledger.errors import DatabaseUnavailableError, problem_responses

router = APIRouter(tags=["health"])

_log = structlog.stdlib.get_logger("ledger.health")


class HealthResponse(BaseModel):
    status: Literal["ok"]


@router.get("/healthz")
def healthz() -> HealthResponse:
    """Liveness: the process is up and serving. Does not touch the database (see /readyz)."""
    return HealthResponse(status="ok")


@router.get("/readyz", responses=problem_responses(503))
def readyz(db: DatabaseDep) -> HealthResponse:
    """Readiness: the database answers a query. 503 until it does, so traffic is routed
    elsewhere (a restart would not help, which is why /healthz does not check this)."""
    try:
        with db.transaction() as conn:
            conn.execute(text("SELECT 1"))
    except DBAPIError as exc:
        # The driver's message (host, port, reason) without a traceback on every probe.
        _log.warning("readyz.database_unavailable", error=str(exc.orig).strip())
        raise DatabaseUnavailableError() from exc
    return HealthResponse(status="ok")
