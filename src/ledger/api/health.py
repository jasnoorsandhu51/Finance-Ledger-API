from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: Literal["ok"]


@router.get("/healthz")
def healthz() -> HealthResponse:
    """Liveness: the process is up and serving. Does not touch the database (see /readyz)."""
    return HealthResponse(status="ok")
