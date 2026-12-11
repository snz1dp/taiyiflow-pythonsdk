from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from typing import TypeVar

from ..hooks import maybe_await
from ..transport import JsonObject, JsonValue
from .tasks import TaskExecutionState

log = logging.getLogger(__name__)

_RECONCILE_CAPACITY = 1000
_LOOKUP_FAILURE_COOLDOWN_SECONDS = 60.0
_V = TypeVar("_V")

_TERMINAL_STATES = {
    "success": TaskExecutionState.SUCCESS,
    "failed": TaskExecutionState.FAILED,
    "offline": TaskExecutionState.FAILED,
    "timeout": TaskExecutionState.TIMEOUT,
    "cancelled": TaskExecutionState.CANCELLED,
}


class TodoDispatchRegistry:
    """In-memory record of todos this worker dispatched as the source side (PN-D).

    Only identity and the last observed platform terminal status are kept;
    the platform stays authoritative and nothing survives a restart. Bounded
    so a long-lived worker cannot accumulate entries without limit.
    """

    def __init__(self, capacity: int = _RECONCILE_CAPACITY) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self._capacity = capacity
        self._terminal_status: OrderedDict[str, str] = OrderedDict()

    def register(self, task_id: str) -> None:
        key = task_id.strip()
        if not key:
            return
        self._terminal_status[key] = ""
        self._terminal_status.move_to_end(key)
        while len(self._terminal_status) > self._capacity:
            self._terminal_status.popitem(last=False)

    def status(self, task_id: str) -> str | None:
        return self._terminal_status.get(task_id.strip())

    def record_terminal(self, task_id: str, status: str) -> bool:
        """Cache the platform terminal status of a dispatched todo.

        Returns True only when the task is registered and the status is new;
        never issues a platform call.
        """
        key = task_id.strip()
        if key not in self._terminal_status or status == self._terminal_status[key]:
            return False
        self._terminal_status[key] = status
        return True


class TaskResultReconciler:
    """Read-only terminal reconciliation driven by task_result notifications (PN-A).

    The only platform call is the task-record lookup, and only for tasks this
    worker executed. A platform/local mismatch is reported to the observer and
    never triggers a cancel, replay or local-state rewrite. Redeliveries are
    deduplicated per ``task_id:status``; a failed lookup puts that task on a
    short cooldown instead of a retry storm.
    """

    def __init__(
        self,
        lookup: Callable[[str], Awaitable[JsonValue]],
        local_state: Callable[[str], TaskExecutionState | None],
        on_mismatch: Callable[[str, str, TaskExecutionState], Awaitable[None] | None],
        dispatch_registry: TodoDispatchRegistry | None = None,
        *,
        capacity: int = _RECONCILE_CAPACITY,
        cooldown_seconds: float = _LOOKUP_FAILURE_COOLDOWN_SECONDS,
    ) -> None:
        if capacity <= 0 or cooldown_seconds < 0:
            raise ValueError("capacity must be positive and cooldown non-negative")
        self._lookup = lookup
        self._local_state = local_state
        self._on_mismatch = on_mismatch
        self._dispatch_registry = dispatch_registry
        self._capacity = capacity
        self._cooldown_seconds = cooldown_seconds
        self._reconciled: OrderedDict[str, None] = OrderedDict()
        self._failed_at: OrderedDict[str, float] = OrderedDict()

    async def on_delivery(self, delivery: JsonObject) -> None:
        """Never raises: reconciliation must not break notification processing."""
        try:
            await self._reconcile(delivery)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("task_result reconciliation failed unexpectedly", exc_info=True)

    async def _reconcile(self, delivery: JsonObject) -> None:
        if delivery.get("intent") != "task_result":
            return
        payload = delivery.get("payload")
        if not isinstance(payload, Mapping):
            return
        task_id = payload.get("task_id")
        status = payload.get("status")
        if not isinstance(task_id, str) or not task_id.strip():
            return
        notified_status = status if isinstance(status, str) else ""
        dedup_key = f"{task_id}:{notified_status}"
        if not _claim(self._reconciled, dedup_key, self._capacity):
            return
        local_state = self._local_state(task_id)
        if local_state is None:
            registry = self._dispatch_registry
            if registry is not None and registry.record_terminal(task_id, notified_status):
                return
            # Not executed or dispatched by this worker: no platform call.
            log.debug("task_result for unknown task %s; no reconciliation query", task_id)
            return
        failed_at = self._failed_at.get(task_id)
        if failed_at is not None and time.monotonic() - failed_at < self._cooldown_seconds:
            # A delivery after the cooldown may reconcile the same status again.
            self._reconciled.pop(dedup_key, None)
            return
        try:
            record = await self._lookup(task_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._failed_at[task_id] = time.monotonic()
            self._failed_at.move_to_end(task_id)
            while len(self._failed_at) > self._capacity:
                self._failed_at.popitem(last=False)
            self._reconciled.pop(dedup_key, None)
            log.warning("task_result reconciliation lookup failed for task %s: %s", task_id, exc)
            return
        self._failed_at.pop(task_id, None)
        platform_status = record.get("status") if isinstance(record, Mapping) else None
        if not isinstance(platform_status, str):
            return
        platform_state = _TERMINAL_STATES.get(platform_status)
        if platform_state is None:
            return
        if platform_state == local_state:
            return
        log.warning(
            "task_result terminal mismatch for task %s: platform=%s, local=%s "
            "(read-only, no action)",
            task_id,
            platform_status,
            local_state.value,
        )
        try:
            await maybe_await(self._on_mismatch(task_id, platform_status, local_state))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("task_result mismatch observer failed for task %s", task_id, exc_info=True)


def _claim(store: OrderedDict[str, _V], key: str, capacity: int) -> bool:
    if key in store:
        return False
    store[key] = None  # type: ignore[assignment]
    while len(store) > capacity:
        store.popitem(last=False)
    return True
