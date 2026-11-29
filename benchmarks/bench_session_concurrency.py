"""Session concurrency benchmark (plan 15.4).

Runs 50/100/200 sessions in parallel, each consuming a short local fake
stream, and reports tracemalloc peak memory and process CPU time per
scale. Trend reference only; memory figures include benchmark scaffolding.

Run: python benchmarks/bench_session_concurrency.py [--scales 50,100,200]
"""

from __future__ import annotations

import argparse
import asyncio
import time
import tracemalloc
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory

from support import close_event, drain, make_agent, message_event, patch_stream, print_header
from taiyiagent import StreamEvent
from taiyiagent.models import ChatRequest

DEFAULT_SCALES = (50, 100, 200)
EVENTS_PER_SESSION = 20


async def run_scale(scale: int, tmp: Path) -> tuple[float, float, float, int]:
    agent = make_agent(
        tmp / f"client-id-{scale}",
        max_sessions=scale,
    )

    async def short_events(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        run_id = f"run-{request.session_id}"
        for index in range(EVENTS_PER_SESSION):
            yield message_event(index, run_id)
            await asyncio.sleep(0)
        yield close_event(run_id)

    patch_stream(agent, short_events)

    tracemalloc.start()
    cpu_started = time.process_time()
    wall_started = time.perf_counter()

    async def one_session(index: int) -> int:
        session = agent.session(f"bench-{scale}-{index}")
        stream = session.chat("benchmark")
        received = await drain(stream)
        assert await stream.wait(10)
        await session.aclose()
        return received

    counts = await asyncio.gather(*(one_session(index) for index in range(scale)))
    wall = time.perf_counter() - wall_started
    cpu = time.process_time() - cpu_started
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    await agent.aclose()
    total = sum(counts)
    expected = scale * (EVENTS_PER_SESSION + 1)
    if total != expected:
        raise RuntimeError(f"expected {expected} events, received {total}")
    return wall, cpu, peak / (1024 * 1024), total


async def run(scales: tuple[int, ...]) -> None:
    print("sessions | events | wall s | cpu s | tracemalloc peak MiB")
    with TemporaryDirectory(prefix="taiyi-bench-sessions-") as tmp:
        for scale in scales:
            wall, cpu, peak_mib, total = await run_scale(scale, Path(tmp))
            print(f"{scale} | {total} | {wall:.3f} | {cpu:.3f} | {peak_mib:.2f}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scales", default=",".join(str(value) for value in DEFAULT_SCALES))
    args = parser.parse_args()
    scales = tuple(int(value) for value in args.scales.split(",") if value.strip())
    if not scales or any(value <= 0 for value in scales):
        raise SystemExit("scales must be positive integers")
    print_header("bench_session_concurrency")
    asyncio.run(run(scales))


if __name__ == "__main__":
    main()
