"""Outbox benchmark (plan 15.4).

Writes 10000 client tool result records into a FileReportOutbox (each put
persists with fsync), measures restart reload, then flushes everything
through ToolResultReporter against a local fake REST endpoint. The default
capacity (1000 entries) is explicitly raised to fit the benchmark scale and
this deviation is reported. Trend reference only, not a release gate.

Run: python benchmarks/bench_outbox.py [--entries N]
"""

from __future__ import annotations

import argparse
import asyncio
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from support import LatencyStats, fake_rest, ok_json, print_header
from taiyiagent.tools.outbox import FileReportOutbox, OutboxLimits, client_result_entry
from taiyiagent.tools.reporter import ReportStatus, ToolResultReporter
from taiyiagent.transport import RestClient

DEFAULT_ENTRIES = 10000


def payload(index: int) -> dict[str, object]:
    return {
        "flow_id": "bench-flow",
        "session_id": "bench-session",
        "message_id": "bench-message",
        "run_id": "bench-run",
        "call_id": f"call-{index}",
        "success": True,
        "result": {"index": index, "text": "benchmark result payload"},
        "error_message": None,
    }


async def run(entries: int) -> None:
    limits = OutboxLimits(
        max_entries=entries,
        max_total_bytes=64 * 1024 * 1024,
    )
    put_latencies_ms: list[float] = []
    with TemporaryDirectory(prefix="taiyi-bench-outbox-") as tmp:
        state_dir = Path(tmp) / "state"
        outbox = FileReportOutbox(state_dir, limits)
        started = time.perf_counter()
        for index in range(entries):
            put_started = time.perf_counter()
            outbox.put(client_result_entry(payload(index)))
            put_latencies_ms.append((time.perf_counter() - put_started) * 1000)
        write_wall = time.perf_counter() - started

        reload_started = time.perf_counter()
        reopened = FileReportOutbox(state_dir, limits)
        reload_wall = time.perf_counter() - reload_started
        if len(reopened.list_all()) != entries:
            raise RuntimeError("reloaded outbox lost entries")

        posts = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal posts
            posts += 1
            return ok_json(request)

        async with fake_rest(handler) as client:
            rest = RestClient("https://bench.invalid", "bench-key", client=client)
            reporter = ToolResultReporter(rest, outbox=reopened)
            flush_started = time.perf_counter()
            outcomes = await reporter.flush_now()
            flush_wall = time.perf_counter() - flush_started
        if posts != entries or any(
            outcome.status is not ReportStatus.REPORTED for outcome in outcomes
        ):
            raise RuntimeError("flush did not report every entry")
        if reopened.list_all():
            raise RuntimeError("outbox not empty after flush")

    stats = LatencyStats.from_samples(put_latencies_ms)
    print(f"entries: {entries} (capacity raised from default 1000 to {entries})")
    print(f"write wall: {write_wall:.3f}s ({entries / write_wall:.0f} entries/s, fsync per put)")
    print(f"restart reload wall: {reload_wall:.3f}s")
    print(f"flush wall: {flush_wall:.3f}s ({entries / flush_wall:.0f} entries/s, fake REST)")
    print("per-put latency ms: count | p50 | p95 | p99 | max | mean")
    print(stats.as_row())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entries", type=int, default=DEFAULT_ENTRIES)
    args = parser.parse_args()
    if args.entries <= 0:
        raise SystemExit("entries must be positive")
    print_header("bench_outbox")
    asyncio.run(run(args.entries))


if __name__ == "__main__":
    main()
