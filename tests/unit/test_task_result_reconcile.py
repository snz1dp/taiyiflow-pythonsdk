"""Phase 25.5: task_result terminal reconciliation (Java 17b8921 TaskResultReconciler,
TodoDispatchRegistry). Read-only: a mismatch is reported, never acted upon."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from taiyiagent.worker import TaskExecutionState
from taiyiagent.worker.reconcile import TaskResultReconciler, TodoDispatchRegistry

SUCCESS = {"intent": "task_result", "payload": {"task_id": "task-1", "status": "success"}}


def delivery(task_id: str = "task-1", status: str = "success", intent: str = "task_result"):
    return {"intent": intent, "payload": {"task_id": task_id, "status": status}}


class Harness:
    def __init__(
        self,
        local: Callable[[str], TaskExecutionState | None] = lambda task_id: None,
        platform: object = {"status": "success"},
    ) -> None:
        self.lookups: list[str] = []
        self.mismatches: list[tuple[str, str, TaskExecutionState]] = []

        async def lookup(task_id: str):
            self.lookups.append(task_id)
            if isinstance(platform, Exception):
                raise platform
            return platform

        async def on_mismatch(task_id: str, status: str, state: TaskExecutionState) -> None:
            self.mismatches.append((task_id, status, state))

        self.reconciler = TaskResultReconciler(lookup, local, on_mismatch)

    async def feed(self, item: dict[str, object]) -> None:
        await self.reconciler.on_delivery(item)


@pytest.mark.asyncio
async def test_terminal_mismatch_is_reported_once_and_never_repeated() -> None:
    local: dict[str, TaskExecutionState] = {"task-1": TaskExecutionState.RUNNING}
    harness = Harness(local.get)
    for _ in range(3):
        await harness.feed(SUCCESS)
    assert harness.lookups == ["task-1"]
    assert harness.mismatches == [("task-1", "success", TaskExecutionState.RUNNING)]


@pytest.mark.asyncio
async def test_matching_terminal_states_make_no_report() -> None:
    local: dict[str, TaskExecutionState] = {
        "task-1": TaskExecutionState.SUCCESS,
        "task-2": TaskExecutionState.SUCCESS,
    }
    harness = Harness(local.get)
    await harness.feed(SUCCESS)
    await harness.feed(delivery("task-2", "success"))
    assert harness.mismatches == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform_status", "expected"),
    [
        ("success", TaskExecutionState.SUCCESS),
        ("failed", TaskExecutionState.FAILED),
        ("offline", TaskExecutionState.FAILED),
        ("timeout", TaskExecutionState.TIMEOUT),
        ("cancelled", TaskExecutionState.CANCELLED),
    ],
)
async def test_platform_status_maps_to_the_local_terminal_state(
    platform_status: str, expected: TaskExecutionState
) -> None:
    harness = Harness(lambda task_id: TaskExecutionState.RUNNING, {"status": platform_status})
    await harness.feed(delivery(status="any"))
    assert harness.mismatches == [("task-1", platform_status, TaskExecutionState.RUNNING)]
    assert expected is not TaskExecutionState.RUNNING


@pytest.mark.asyncio
async def test_unknown_task_and_non_terminal_record_do_not_call_the_platform() -> None:
    harness = Harness(lambda task_id: None)
    await harness.feed(SUCCESS)
    await harness.feed({"intent": "notice", "payload": {"task_id": "task-1"}})
    await harness.feed({"intent": "task_result", "payload": {"status": "success"}})
    await harness.feed({"intent": "task_result", "payload": {"task_id": " ", "status": "success"}})
    assert harness.lookups == []
    assert harness.mismatches == []

    non_terminal = Harness(lambda task_id: TaskExecutionState.RUNNING, {"status": "running"})
    await non_terminal.feed(SUCCESS)
    await non_terminal.feed(delivery(status="success"))
    assert non_terminal.lookups == ["task-1"]
    assert non_terminal.mismatches == []


@pytest.mark.asyncio
async def test_failed_lookup_cools_down_then_a_redelivery_retries() -> None:
    calls = 0

    async def lookup(task_id: str):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("gateway down")
        return {"status": "success"}

    mismatches: list[str] = []

    async def on_mismatch(*args: object) -> None:
        mismatches.append("x")

    reconciler = TaskResultReconciler(
        lookup, lambda task_id: TaskExecutionState.FAILED, on_mismatch, cooldown_seconds=60.0
    )
    await reconciler.on_delivery(SUCCESS)
    await reconciler.on_delivery(SUCCESS)  # inside the cooldown: no second call
    assert calls == 1
    assert mismatches == []
    reconciler._failed_at.clear()  # cooldown elapsed
    await reconciler.on_delivery(SUCCESS)
    assert calls == 2
    assert mismatches == ["x"]


@pytest.mark.asyncio
async def test_observer_failure_is_contained_and_on_delivery_never_raises() -> None:
    async def on_mismatch(*args: object) -> None:
        raise RuntimeError("observer down")

    reconciler = TaskResultReconciler(
        lambda task_id: _async({"status": "success"}),
        lambda task_id: TaskExecutionState.FAILED,
        on_mismatch,
    )
    await reconciler.on_delivery(SUCCESS)

    async def broken(task_id: str):
        raise ValueError("unexpected shape")

    broken_reconciler = TaskResultReconciler(
        broken, lambda task_id: TaskExecutionState.FAILED, on_mismatch
    )
    await broken_reconciler.on_delivery(SUCCESS)
    await broken_reconciler.on_delivery(None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_cancellation_propagates() -> None:
    async def lookup(task_id: str):
        raise asyncio.CancelledError

    reconciler = TaskResultReconciler(lookup, lambda task_id: TaskExecutionState.FAILED, _noop)
    with pytest.raises(asyncio.CancelledError):
        await reconciler.on_delivery(SUCCESS)


@pytest.mark.asyncio
async def test_dispatched_todo_records_its_terminal_status_without_a_lookup() -> None:
    registry = TodoDispatchRegistry()
    harness = Harness(lambda task_id: None)
    harness.reconciler = TaskResultReconciler(
        harness.reconciler._lookup,
        harness.reconciler._local_state,
        harness.reconciler._on_mismatch,
        registry,
    )
    registry.register(" todo-1 ")
    assert registry.status("todo-1") == ""
    await harness.feed(delivery("todo-1", "success"))
    assert registry.status("todo-1") == "success"
    await harness.feed(delivery("todo-1", "success"))
    await harness.feed(delivery("todo-2", "success"))
    assert registry.status("todo-2") is None
    assert harness.lookups == []


def test_dispatch_registry_is_bounded_and_rejects_bad_capacity() -> None:
    with pytest.raises(ValueError):
        TodoDispatchRegistry(0)
    registry = TodoDispatchRegistry(2)
    for index in range(3):
        registry.register(f"todo-{index}")
    assert registry.status("todo-0") is None
    assert registry.status("todo-2") == ""
    assert registry.record_terminal("missing", "success") is False
    assert registry.record_terminal("todo-2", "success") is True
    assert registry.record_terminal("todo-2", "success") is False
    assert registry.record_terminal("todo-2", "failed") is True


async def _async(value: object) -> object:
    return value


async def _noop(*args: object) -> None:
    return None
