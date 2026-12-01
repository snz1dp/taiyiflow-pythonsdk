from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from enum import StrEnum
from typing import Any

from ..transport import ToolCallRecord, ToolCallRecordClient
from ..transport.suspended import SuspendedToolCallClient
from .outbox import InMemoryReportOutbox, OutboxStatus, OutboxType

log = logging.getLogger(__name__)

# Run/call fallback only surfaces states that prove a deterministic outcome;
# anything else stays unknown so nothing is ever replayed blindly.
_DETERMINISTIC_FALLBACK_STATES = frozenset(
    {"success", "error", "client_paused", "cancelled", "waiting", "uncertain"}
)


class ReconcileVerdict(StrEnum):
    RECEIVED = "received"
    DISCARD_PAUSED = "discard_paused"
    UNKNOWN = "unknown"


class PlatformResultReconciler:
    """Classify compensation entries against platform tool call records.

    Only classifies; never replays a result whose platform state is unknown.
    """

    def __init__(
        self,
        records: ToolCallRecordClient,
        suspended_calls: SuspendedToolCallClient | None = None,
    ) -> None:
        """``suspended_calls`` is an optional run/call-keyed fallback used only when
        the message-scoped record query finds nothing: after a cancelled agent loop
        the backend rebinds in-flight records' message_id to the surviving message
        (dangling-anchor settlement), so the original message_id no longer locates
        the record. Never used to prove receipt for replay — only terminal / pause /
        cancel / suspend-accepted states resolve an entry.
        """
        self._records = records
        self._suspended_calls = suspended_calls

    async def classify(
        self,
        flow_id: str,
        session_id: str,
        run_id: str | None,
        call_ids_by_message: Mapping[str, Collection[str]],
    ) -> ReconcileVerdict:
        if not call_ids_by_message:
            return ReconcileVerdict.UNKNOWN
        any_paused = False
        for message_id, call_ids in call_ids_by_message.items():
            if not message_id.strip() or not call_ids:
                return ReconcileVerdict.UNKNOWN
            try:
                by_call_id = await self._records.by_call_id(flow_id, session_id, message_id, run_id)
            except Exception:
                log.debug(
                    "Tool call record query failed for message %s; keeping entry unresolved",
                    message_id,
                )
                return ReconcileVerdict.UNKNOWN
            for call_id in call_ids:
                record = by_call_id.get(call_id)
                if record is None:
                    record = await self._find_by_run_call(run_id, call_id)
                if record is None:
                    return ReconcileVerdict.UNKNOWN
                if record.result_received:
                    continue
                if record.frozen_paused or record.cancelled:
                    # Both are deterministic terminal rejections on the callback
                    # path (tool_call_paused / tool_call_cancelled): discard, never replay.
                    any_paused = True
                    continue
                return ReconcileVerdict.UNKNOWN
        return ReconcileVerdict.DISCARD_PAUSED if any_paused else ReconcileVerdict.RECEIVED

    async def suspend_accepted(self, payload: Mapping[str, Any]) -> bool:
        """Whether the platform already accepted a suspend declaration for this payload.

        A waiting/uncertain record proves the declaration itself was received and
        must not be re-posted; the final result arrives through the external channel.
        Terminal states prove later resolution. Unknown states never resolve.
        """
        fields: dict[str, str] = {}
        for field in ("flow_id", "session_id", "run_id", "message_id", "call_id"):
            value = payload.get(field)
            if not isinstance(value, str) or not value:
                return False
            fields[field] = value
        try:
            by_call_id = await self._records.by_call_id(
                fields["flow_id"], fields["session_id"], fields["message_id"], fields["run_id"]
            )
        except Exception:
            log.debug(
                "Tool call record query failed for message %s; keeping suspend entry unresolved",
                fields["message_id"],
            )
            return False
        record = by_call_id.get(fields["call_id"])
        if record is None:
            record = await self._find_by_run_call(fields["run_id"], fields["call_id"])
        return record is not None and record.suspend_accepted

    async def _find_by_run_call(self, run_id: str | None, call_id: str) -> ToolCallRecord | None:
        """Run/call-keyed fallback for records whose message_id was rebound by the
        backend's dangling-anchor settlement after a cancelled loop."""
        if self._suspended_calls is None or not run_id or not call_id:
            return None
        try:
            call = await self._suspended_calls.get(run_id, call_id)
        except Exception:
            log.debug(
                "Run/call record fallback failed for %s/%s; keeping entry unresolved",
                run_id,
                call_id,
            )
            return None
        if call.status not in _DETERMINISTIC_FALLBACK_STATES:
            return None
        return ToolCallRecord(
            call_id=call.call_id,
            status=call.status,
            message_id=None,
            run_id=call.run_id,
            raw={},
        )

    async def classify_client_payload(self, payload: Mapping[str, Any]) -> ReconcileVerdict:
        fields: dict[str, str] = {}
        for field in ("flow_id", "session_id", "run_id", "message_id", "call_id"):
            value = payload.get(field)
            if not isinstance(value, str) or not value:
                return ReconcileVerdict.UNKNOWN
            fields[field] = value
        return await self.classify(
            fields["flow_id"],
            fields["session_id"],
            fields["run_id"],
            {fields["message_id"]: {fields["call_id"]}},
        )

    async def classify_checkpoint_payload(
        self, results: Any, flow_id: str, session_id: str, run_id: str | None
    ) -> ReconcileVerdict:
        grouped: dict[str, set[str]] = {}
        if isinstance(results, list):
            for result in results:
                if not isinstance(result, dict):
                    return ReconcileVerdict.UNKNOWN
                message_id = result.get("message_id")
                call_id = result.get("call_id")
                if not isinstance(message_id, str) or not isinstance(call_id, str):
                    return ReconcileVerdict.UNKNOWN
                grouped.setdefault(message_id, set()).add(call_id)
        return await self.classify(flow_id, session_id, run_id, grouped)

    async def classify_checkpoint_calls(
        self,
        results: Any,
        flow_id: str,
        session_id: str,
        run_id: str | None,
        call_ids: Collection[str],
    ) -> ReconcileVerdict:
        wanted = set(call_ids)
        grouped: dict[str, set[str]] = {}
        if isinstance(results, list):
            for result in results:
                if not isinstance(result, dict):
                    continue
                call_id = result.get("call_id")
                if not isinstance(call_id, str) or call_id not in wanted:
                    continue
                message_id = result.get("message_id")
                if not isinstance(message_id, str) or not message_id:
                    return ReconcileVerdict.UNKNOWN
                grouped.setdefault(message_id, set()).add(call_id)
        if sum(len(group) for group in grouped.values()) != len(wanted):
            return ReconcileVerdict.UNKNOWN
        return await self.classify(flow_id, session_id, run_id, grouped)


async def reconcile_outbox_dead_letters(
    outbox: InMemoryReportOutbox,
    records: ToolCallRecordClient,
    suspended_calls: SuspendedToolCallClient | None = None,
) -> int:
    """Resolve dead-letter entries against platform records on reconnect.

    Received, pause-frozen or cancelled entries are deleted; unknown states are
    kept and never replayed. Suspend declarations are only resolved when the
    platform proves the declaration was accepted (waiting/uncertain/terminal):
    a waiting record is not a final result — the final result arrives through
    the external channel, so the declaration must never be re-posted.
    """
    reconciler = PlatformResultReconciler(records, suspended_calls)
    resolved = 0
    for entry in outbox.list_all():
        if entry.status is not OutboxStatus.DEAD_LETTER:
            continue
        if entry.type is OutboxType.CLIENT_TOOL_RESULT:
            if isinstance(entry.payload, dict) and entry.payload.get("suspend") is not None:
                if not await reconciler.suspend_accepted(entry.payload):
                    continue
                verdict = ReconcileVerdict.RECEIVED
            else:
                verdict = (
                    await reconciler.classify_client_payload(entry.payload)
                    if isinstance(entry.payload, dict)
                    else ReconcileVerdict.UNKNOWN
                )
        elif entry.type is OutboxType.CHECKPOINT_TOOL_RESULTS:
            verdict = await reconciler.classify_checkpoint_payload(
                entry.payload, entry.flow_id or "", entry.session_id or "", entry.run_id
            )
        else:
            continue
        if verdict is ReconcileVerdict.UNKNOWN:
            continue
        try:
            outbox.delete(entry.id)
            resolved += 1
        except Exception:
            log.warning("Unable to delete reconciled dead-letter %s", entry.id)
    return resolved
