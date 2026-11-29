"""Observable worker events for alerting integrations (plan section 3.4).

Events are immutable snapshots delivered to ``WorkerHook.on_event``. They carry
identifiers and state only — never tokens, credential headers or tool result
bodies — and observing them must not change execution semantics.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from ..transport import JsonObject


class WorkerEventKind(StrEnum):
    CONNECTION = "connection"
    TASK = "task"
    OUTBOX = "outbox"
    ERROR = "error"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@dataclass(frozen=True, slots=True)
class WorkerEvent:
    """A single worker observation: connection, task, outbox or error.

    ``action`` values are frozen in plan section 3.4: ``connected`` /
    ``disconnected`` / ``kicked`` / ``refused`` for connections, ``started`` /
    ``finished`` for tasks, ``flushed`` / ``flush_failed`` for the outbox, and
    the error stage (``start`` / ``task`` / ``drain`` / ``report-outbox`` /
    ``hook``) for errors.
    """

    kind: WorkerEventKind
    action: str
    detail: JsonObject = field(default_factory=dict)
    occurred_at: str = field(default_factory=_utc_now)
