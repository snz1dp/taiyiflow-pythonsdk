from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from enum import StrEnum
from typing import Any

from ..transport import ToolCallRecordClient
from .outbox import InMemoryReportOutbox, OutboxStatus, OutboxType

log = logging.getLogger(__name__)


class ReconcileVerdict(StrEnum):
    RECEIVED = "received"
    DISCARD_PAUSED = "discard_paused"
    UNKNOWN = "unknown"


class PlatformResultReconciler:
    """Classify compensation entries against platform tool call records.

    Only classifies; never replays a result whose platform state is unknown.
    """

    def __init__(self, records: ToolCallRecordClient) -> None:
        self._records = records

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
                    return ReconcileVerdict.UNKNOWN
                if record.result_received:
                    continue
                if record.frozen_paused:
                    any_paused = True
                    continue
                return ReconcileVerdict.UNKNOWN
        return ReconcileVerdict.DISCARD_PAUSED if any_paused else ReconcileVerdict.RECEIVED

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
    outbox: InMemoryReportOutbox, records: ToolCallRecordClient
) -> int:
    """Resolve dead-letter entries against platform records on reconnect.

    Received or pause-frozen entries are deleted; unknown states are kept and
    never replayed.
    """
    reconciler = PlatformResultReconciler(records)
    resolved = 0
    for entry in outbox.list_all():
        if entry.status is not OutboxStatus.DEAD_LETTER:
            continue
        if entry.type is OutboxType.CLIENT_TOOL_RESULT:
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
