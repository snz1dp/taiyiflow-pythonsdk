from __future__ import annotations

import time
from dataclasses import dataclass

DEFAULT_LEASE_TTL = 300.0


@dataclass(frozen=True, slots=True)
class _Lease:
    owner: str
    expires_at: float


class ResumeLeaseRegistry:
    """In-process resume lease registry, the single-instance equivalent of Electron's
    agent-loop-resume-lock: one owner per checkpoint key, atomic acquisition,
    owner-matched release, and takeover of expired leases.
    """

    def __init__(self, default_ttl: float = DEFAULT_LEASE_TTL) -> None:
        if default_ttl <= 0:
            raise ValueError("default_ttl must be positive")
        self._default_ttl = default_ttl
        self._leases: dict[str, _Lease] = {}

    def try_acquire(self, key: str, owner: str, ttl: float | None = None) -> bool:
        now = time.monotonic()
        effective = self._default_ttl if ttl is None else ttl
        candidate = _Lease(owner, now + max(0.001, effective))
        existing = self._leases.get(key)
        if existing is None or existing.expires_at <= now or existing.owner == owner:
            self._leases[key] = candidate
            return True
        return False

    def release(self, key: str, owner: str) -> None:
        existing = self._leases.get(key)
        if existing is not None and existing.owner == owner:
            del self._leases[key]
