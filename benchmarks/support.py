"""Shared helpers for offline performance benchmarks (plan 15.4).

Benchmarks only exercise the SDK against local fakes: a patched stream
generator and an httpx MockTransport. No real network access, no real
credentials, and all filesystem state lives in temporary directories.
Results are trend references only, never release gates.
"""

from __future__ import annotations

import math
import platform
import statistics
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from taiyiagent import StreamEvent, TaiyiAgent
from taiyiagent.models import ChatRequest
from taiyiagent.transport.config import ServiceConfig

BASE_URL = "https://bench.invalid"


def make_agent(identity_path: Path, **overrides: Any) -> TaiyiAgent:
    """Agent wired for offline benchmarks: no builtin tools, explicit SSE,
    unlimited local concurrency, and a pre-seeded service config so no
    benchmark path ever touches /api/v1/config."""
    options: dict[str, Any] = {
        "base_url": BASE_URL,
        "flow_id": "bench-flow",
        "api_key": "bench-key",
        "stream_protocol": "sse",
        "identity_path": identity_path,
        "enable_builtin_tools": False,
    }
    options.update(overrides)
    agent = TaiyiAgent(**options)
    agent._service_config = ServiceConfig({"client_max_session_concurrency": -1})
    return agent


def patch_stream(
    agent: TaiyiAgent,
    factory: Callable[[ChatRequest], AsyncIterator[StreamEvent]],
) -> None:
    """Replace the transport-level stream opener with a local fake,
    mirroring the seam used by the unit tests."""

    async def open_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        return factory(request)

    agent._open_stream = open_stream  # type: ignore[method-assign]


def message_event(index: int, run_id: str, *, born: float | None = None) -> StreamEvent:
    data: dict[str, Any] = {"chunk": f"chunk-{index}", "run_id": run_id}
    if born is not None:
        data["bench_born"] = born
    return StreamEvent(event="message", data=data)


def close_event(run_id: str) -> StreamEvent:
    return StreamEvent(event="close", data={"reason": "done", "run_id": run_id})


def fake_rest(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def ok_json(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"success": True})


@dataclass(frozen=True, slots=True)
class LatencyStats:
    """Latency distribution in milliseconds."""

    count: int
    p50: float
    p95: float
    p99: float
    max: float
    mean: float

    @classmethod
    def from_samples(cls, samples_ms: list[float]) -> LatencyStats:
        if not samples_ms:
            raise ValueError("latency samples must not be empty")
        ordered = sorted(samples_ms)
        return cls(
            count=len(ordered),
            p50=_percentile(ordered, 50),
            p95=_percentile(ordered, 95),
            p99=_percentile(ordered, 99),
            max=ordered[-1],
            mean=statistics.fmean(ordered),
        )

    def as_row(self) -> str:
        return (
            f"{self.count} | {self.p50:.3f} | {self.p95:.3f} | "
            f"{self.p99:.3f} | {self.max:.3f} | {self.mean:.3f}"
        )


def _percentile(ordered: list[float], percent: float) -> float:
    if len(ordered) == 1:
        return ordered[0]
    rank = (percent / 100) * (len(ordered) - 1)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower)


async def run_timed(work: Callable[[], Awaitable[Any]]) -> tuple[float, Any]:
    """Wall-clock seconds plus the work result."""
    started = time.perf_counter()
    result = await work()
    return time.perf_counter() - started, result


def environment_markdown() -> str:
    uname = platform.uname()
    cpu = platform.processor() or uname.machine
    return (
        f"- OS: {uname.system} {uname.release} ({uname.machine})\n"
        f"- CPU: {cpu}\n"
        f"- Python: {sys.version.split()[0]} ({sys.implementation.name})"
    )


def print_header(name: str) -> None:
    print(f"== {name} ==")
    print(environment_markdown())
    print()


async def drain(stream: AsyncIterator[StreamEvent]) -> int:
    count = 0
    async for _ in stream:
        count += 1
    return count
