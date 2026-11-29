"""Tool dispatch benchmark (plan 15.4).

Dispatches 100 concurrent tool calls through the full chain
(Permission -> before -> takeover -> plugin -> after) and reports the
per-call dispatch latency distribution plus the batch wall clock.
The plugin handler is a trivial local echo; no shell, no network.

Run: python benchmarks/bench_tool_dispatch.py [--calls N] [--rounds R]
"""

from __future__ import annotations

import argparse
import asyncio
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from support import LatencyStats, make_agent, print_header
from taiyiagent import (
    PermissionPolicy,
    ToolCall,
    ToolExecutionContext,
    ToolExecutionHook,
    ToolResult,
)

DEFAULT_CALLS = 100
DEFAULT_ROUNDS = 5


class PassthroughHook(ToolExecutionHook):
    """Exercises every hook stage without changing semantics."""

    async def before(self, session_id: str, tool_call: ToolCall) -> ToolCall | None:
        return tool_call

    async def takeover(self, session_id: str, tool_call: ToolCall) -> ToolResult | None:
        return None

    async def after(self, session_id: str, tool_call: ToolCall, result: ToolResult) -> ToolResult:
        return result


def make_call(index: int) -> ToolCall:
    return ToolCall(
        id=f"call-{index}",
        name="bench_echo",
        arguments={"index": index},
        flow_id="bench-flow",
        session_id="bench-session",
        run_id="bench-run",
        message_id="bench-message",
    )


async def run(calls: int, rounds: int) -> None:
    context = ToolExecutionContext(session_id="bench-session", run_id="bench-run")
    hook = PassthroughHook()
    latencies_ms: list[float] = []
    batch_walls: list[float] = []

    with TemporaryDirectory(prefix="taiyi-bench-tools-") as tmp:
        agent = make_agent(Path(tmp) / "client-id", permission_policy=PermissionPolicy.AUTO)

        async def echo(_context: ToolExecutionContext, call: ToolCall) -> ToolResult:
            return ToolResult.ok(call.id, call.arguments_dict)

        agent.register_tool("bench_echo", echo)

        async def timed_dispatch(index: int) -> None:
            started = time.perf_counter()
            result = await agent.tools.dispatch(context, make_call(index), tool_hooks=[hook])
            latencies_ms.append((time.perf_counter() - started) * 1000)
            if not result.success:
                raise RuntimeError(f"dispatch failed: {result.error}")

        for _ in range(rounds):
            started = time.perf_counter()
            await asyncio.gather(*(timed_dispatch(index) for index in range(calls)))
            batch_walls.append(time.perf_counter() - started)
        await agent.aclose()

    stats = LatencyStats.from_samples(latencies_ms)
    print(f"concurrent calls per batch: {calls}, rounds: {rounds}")
    print(
        f"batch wall clock s: min {min(batch_walls):.4f} / mean "
        f"{sum(batch_walls) / len(batch_walls):.4f} / max {max(batch_walls):.4f}"
    )
    print("per-call dispatch latency ms: count | p50 | p95 | p99 | max | mean")
    print(stats.as_row())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calls", type=int, default=DEFAULT_CALLS)
    parser.add_argument("--rounds", type=int, default=DEFAULT_ROUNDS)
    args = parser.parse_args()
    if args.calls <= 0 or args.rounds <= 0:
        raise SystemExit("calls and rounds must be positive")
    print_header("bench_tool_dispatch")
    asyncio.run(run(args.calls, args.rounds))


if __name__ == "__main__":
    main()
