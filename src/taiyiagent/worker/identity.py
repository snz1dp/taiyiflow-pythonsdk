from __future__ import annotations

from collections.abc import Awaitable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

from ..errors import ConfigurationError


class WorkerRole(StrEnum):
    COLLABORATION_WORKER = "collaboration_worker"
    PRIMARY_CLI = "primary_cli"


@dataclass(frozen=True, order=True)
class Ability:
    name: str

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ConfigurationError("Ability name is required")

    @classmethod
    def shell(cls) -> Ability:
        return cls("shell")

    @classmethod
    def files(cls) -> Ability:
        return cls("files")

    @classmethod
    def search(cls) -> Ability:
        return cls("search")


@dataclass(frozen=True)
class WorkerIdentity:
    worker_id: str
    display_name: str

    def __post_init__(self) -> None:
        if not self.worker_id.strip() or not self.display_name.strip():
            raise ConfigurationError("worker_id and display_name are required")


@dataclass(frozen=True)
class WorkerRegistrationRequest:
    display_name: str
    role: WorkerRole
    abilities: frozenset[Ability] = field(default_factory=frozenset)


@dataclass(frozen=True)
class WorkerRegistrationResult:
    identity: WorkerIdentity


class WorkerIdentityValidator(Protocol):
    def validate(
        self,
        identity: WorkerIdentity,
        role: WorkerRole,
        abilities: frozenset[Ability],
    ) -> Awaitable[None] | None: ...


@dataclass(frozen=True)
class ConfiguredIdentityValidator:
    """Built-in floor validator bound to ``identity.worker-id``.

    Once bound (the CLI binds ``config.identity.worker-id`` after the no-argument
    construction every ``extensions.*`` entry goes through), an identity whose
    ``worker_id`` differs from it is rejected; unbound or blank, everything is
    allowed. It does not replace deployment-specific identity governance.
    """

    worker_id: str = ""

    def bind(self, worker_id: str) -> ConfiguredIdentityValidator:
        return ConfiguredIdentityValidator(worker_id)

    def validate(
        self,
        identity: WorkerIdentity,
        role: WorkerRole,
        abilities: frozenset[Ability],
    ) -> None:
        expected = self.worker_id.strip()
        if expected and identity.worker_id.strip() != expected:
            raise ConfigurationError("Worker identity does not match identity.worker-id")


class WorkerRegistrar(Protocol):
    def register(
        self,
        request: WorkerRegistrationRequest,
    ) -> Awaitable[WorkerRegistrationResult] | WorkerRegistrationResult: ...
