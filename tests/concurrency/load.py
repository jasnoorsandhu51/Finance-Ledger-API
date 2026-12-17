"""Firing many HTTP requests at the live server at once."""

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx2 as httpx


@dataclass(frozen=True)
class Call:
    method: str
    path: str
    json: Any = None
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Outcome:
    call: Call
    status: int
    body: Any
    headers: httpx.Headers
    latency_ms: float


@dataclass(frozen=True)
class Run:
    outcomes: list[Outcome]
    elapsed_s: float

    def statuses(self) -> dict[int, int]:
        counts: dict[int, int] = {}
        for o in self.outcomes:
            counts[o.status] = counts.get(o.status, 0) + 1
        return dict(sorted(counts.items()))


def fire(base_url: str, calls: Sequence[Call], concurrency: int) -> Run:
    """Send every call, at most `concurrency` in flight at once; outcomes in call order."""
    return asyncio.run(_fire(base_url, calls, concurrency))


async def _fire(base_url: str, calls: Sequence[Call], concurrency: int) -> Run:
    gate = asyncio.Semaphore(concurrency)
    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
    # Generous timeout: under load a request may queue for a DB connection; a timeout
    # here would look like a server bug.
    async with httpx.AsyncClient(base_url=base_url, limits=limits, timeout=60) as client:

        async def send(call: Call) -> Outcome:
            async with gate:
                start = time.perf_counter()
                resp = await client.request(
                    call.method, call.path, json=call.json, headers=call.headers
                )
                latency_ms = (time.perf_counter() - start) * 1000
            body = resp.json() if resp.content else None
            return Outcome(call, resp.status_code, body, resp.headers, latency_ms)

        start = time.perf_counter()
        outcomes = await asyncio.gather(*(send(c) for c in calls))
        return Run(list(outcomes), time.perf_counter() - start)
