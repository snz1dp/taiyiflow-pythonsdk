"""Event throughput benchmark (plan 15.4).

A local fake stream produces 1000 message events per second; the benchmark
measures the end-to-end latency from producer yield to consumer receipt
through the real session pipeline (bounded queue, watchdog, hooks), plus
the achieved throughput. Trend reference only, not a release gate.

Run: python benchmarks/bench_event_throughput.py [--events N] [--rate R]
"""

from __future__ import annotations

import argparse
import asyncio
import time
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory

from support import (
    LatencyStats,
    close_event,
    make_agent,
    message_event,
    patch_stream,
    print_header,
)
from taiyiagent import StreamEvent
from taiyiagent.models import ChatRequest

DEFAULT_EVENTS = 5000
DEFAULT_RATE = 1000.0


async def run(events: int, rate: float) -> None:
    interval = 1.0 / rate
    latencies_ms: list[float] = []

    with TemporaryDirectory(prefix="taiyi-bench-events-") as tmp:
        agent = make_agent(Path(tmp) / "client-id")

        async def paced_events(request: ChatRequest) -> AsyncIterator[StreamEvent]:
            run_id = f"run-{request.session_id}"
            started = time.perf_counter()
            for index in range(events):
                target = started + index * interval
                delay = target - time.perf_counter()
                if delay > 0:
                    await asyncio.sleep(delay)
                yield message_event(index, run_id, born=time.perf_counter())
            yield close_event(run_id)

        patch_stream(agent, paced_events)
        session = agent.session("bench-events")
        stream = session.chat("benchmark")
        wall_started = time.perf_counter()
        received = 0
        async for event in stream:
            if event.is_message:
                born = event.data.get("bench_born")
                if isinstance(born, float):
                    latencies_ms.append((time.perf_counter() - born) * 1000)
                received += 1
        elapsed = time.perf_counter() - wall_started
        assert await stream.wait(5)
        await agent.aclose()

    if received != events:
        raise RuntimeError(f"expected {events} message events, received {received}")
    stats = LatencyStats.from_samples(latencies_ms)
    print(f"target rate: {rate:.0f} events/s, events: {events}")
    print(f"achieved throughput: {received / elapsed:.1f} events/s (wall {elapsed:.3f}s)")
    print("latency ms: count | p50 | p95 | p99 | max | mean")
    print(stats.as_row())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=DEFAULT_EVENTS)
    parser.add_argument("--rate", type=float, default=DEFAULT_RATE)
    args = parser.parse_args()
    if args.events <= 0 or args.rate <= 0:
        raise SystemExit("events and rate must be positive")
    print_header("bench_event_throughput")
    asyncio.run(run(args.events, args.rate))


if __name__ == "__main__":
    main()
