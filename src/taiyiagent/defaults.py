from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

from .errors import ConfigurationError

if TYPE_CHECKING:
    from .models import ChatRequest

MAX_RELATION_SESSIONS = 5


class ImageGeneration(StrEnum):
    AUTO = "auto"
    ON = "on"
    OFF = "off"


@dataclass(frozen=True)
class RequestDefaults:
    """Agent-level defaults filled into every new start request when the caller
    leaves the corresponding field unset; explicit per-request values always win."""

    request_type: Literal["ask", "agent", "plan"] | None = None
    input_type: str = "chat"
    output_type: str = "chat"
    model: str | None = None
    reasoning: bool | None = None
    internet_search: bool | None = None
    knowledge_scopes: list[str] | str | None = None
    knowledge_docs: list[str] | str | None = None
    auto_loop_enabled: bool = False
    auto_loop_max_rounds: int | None = None
    image_generation: ImageGeneration = ImageGeneration.AUTO
    group_id: str | None = None
    relation_sessions: tuple[str, ...] = ()
    agent_app_id: str | None = None
    agent_app_owner_id: str | None = None
    client_context_dir: str | None = None
    long_term_memory_enabled: bool | None = None
    cross_session_memory_enabled: bool | None = None

    def __post_init__(self) -> None:
        if not self.input_type.strip() or not self.output_type.strip():
            raise ConfigurationError("input_type and output_type must not be blank")
        if self.auto_loop_max_rounds is not None and self.auto_loop_max_rounds < 0:
            raise ConfigurationError("auto_loop_max_rounds must be >= 0")
        normalized: list[str] = []
        for session_id in self.relation_sessions:
            if not session_id.strip():
                raise ConfigurationError("relation_sessions entries must not be blank")
            trimmed = session_id.strip()
            if trimmed not in normalized:
                normalized.append(trimmed)
        if len(normalized) > MAX_RELATION_SESSIONS:
            raise ConfigurationError(
                f"relation_sessions supports at most {MAX_RELATION_SESSIONS} sessions"
            )
        object.__setattr__(self, "relation_sessions", tuple(normalized))

    def apply_to(self, request: ChatRequest) -> None:
        if request.request_type is None and self.request_type is not None:
            request.request_type = self.request_type
        if request.input_type is None:
            request.input_type = self.input_type
        if request.output_type is None:
            request.output_type = self.output_type
        if request.model_key is None and self.model is not None:
            request.model_key = self.model
        if request.reasoning_enabled is None and self.reasoning is not None:
            request.reasoning_enabled = self.reasoning
        if request.internet_search is None and self.internet_search is not None:
            request.internet_search = self.internet_search
        if request.knowledge_scopes is None and self.knowledge_scopes is not None:
            request.knowledge_scopes = deepcopy(self.knowledge_scopes)
        if request.knowledge_docs is None and self.knowledge_docs is not None:
            request.knowledge_docs = deepcopy(self.knowledge_docs)
        if request.agent_auto_loop_enabled is None:
            request.agent_auto_loop_enabled = self.auto_loop_enabled
        if request.agent_auto_loop_max_rounds is None and self.auto_loop_max_rounds is not None:
            request.agent_auto_loop_max_rounds = self.auto_loop_max_rounds
        if (
            request.image_generation_enabled is None
            and self.image_generation is not ImageGeneration.AUTO
        ):
            request.image_generation_enabled = self.image_generation is ImageGeneration.ON
        if request.group_id is None and self.group_id is not None:
            request.group_id = self.group_id
        if request.relation_sessions is None and self.relation_sessions:
            request.relation_sessions = list(self.relation_sessions)
        if request.agent_app_id is None and self.agent_app_id is not None:
            request.agent_app_id = self.agent_app_id
        if request.agent_app_owner_id is None and self.agent_app_owner_id is not None:
            request.agent_app_owner_id = self.agent_app_owner_id
        if request.client_context_dir is None and self.client_context_dir is not None:
            request.client_context_dir = self.client_context_dir
        if request.long_term_memory_enabled is None and self.long_term_memory_enabled is not None:
            request.long_term_memory_enabled = self.long_term_memory_enabled
        if (
            request.cross_session_memory_enabled is None
            and self.cross_session_memory_enabled is not None
        ):
            request.cross_session_memory_enabled = self.cross_session_memory_enabled
