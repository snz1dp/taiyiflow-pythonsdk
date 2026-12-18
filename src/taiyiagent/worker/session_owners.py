from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..agent import TaiyiAgent

log = logging.getLogger(__name__)

SESSION_OWNERS_FILENAME = "session-owners.json"


class SessionOwnerStore:
    """Session owner bindings (``"<flow_id>\\0<session_id>"`` -> owner) kept in the
    worker state directory, so a session resumed after a restart lands in its source
    user's shared workspace again.

    Without a state directory nothing is persisted and every call is a no-op; a
    write failure is logged and never propagated to the task.
    """

    def __init__(self, state_dir: str | Path | None) -> None:
        self._path = Path(state_dir) / SESSION_OWNERS_FILENAME if state_dir is not None else None
        self._owners: dict[str, str] | None = None

    @property
    def path(self) -> Path | None:
        return self._path

    def bind(self, flow_id: str, session_id: str, owner: str) -> None:
        if self._path is None or not session_id:
            return
        key = f"{flow_id}\0{session_id}"
        owners = self._entries()
        if owners.get(key) == owner:
            return
        owners[key] = owner
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._path.with_name(f".{self._path.name}.{uuid.uuid4().hex}.tmp")
            temporary.write_text(json.dumps(owners, ensure_ascii=False), encoding="utf-8")
            temporary.replace(self._path)
        except OSError:
            log.warning(
                "Unable to persist session workspace bindings in %s; "
                "sessions resumed after a restart may not share their workspace",
                self._path.name,
                exc_info=True,
            )

    def restore(self, agent: TaiyiAgent, flow_id: str) -> None:
        """Bind every persisted session of ``flow_id`` to its owner."""
        for key, owner in self._entries().items():
            bound_flow, _, session_id = key.partition("\0")
            if bound_flow == flow_id:
                agent.bind_session_owner(flow_id, session_id, owner)

    def _entries(self) -> dict[str, str]:
        if self._path is None:
            return {}
        if self._owners is None:
            self._owners = self._read()
        return self._owners

    def _read(self) -> dict[str, str]:
        try:
            value = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            log.warning(
                "Unable to read %s; session workspace bindings start empty",
                self._path.name,
                exc_info=True,
            )
            return {}
        if not isinstance(value, dict):
            return {}
        return {
            key: owner
            for key, owner in value.items()
            if isinstance(key, str) and isinstance(owner, str)
        }
