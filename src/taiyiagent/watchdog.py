from __future__ import annotations

import asyncio


class StreamIdleWatchdog:
    """Stream-level idle guard. While any tool execution is in flight the tool
    period applies instead of the idle period; an idle timeout of 0 disables
    idle checks but keeps the tool period active."""

    MIN_TOOL_TIMEOUT = 31 * 60.0
    TOOL_TIMEOUT_MARGIN = 60.0

    @classmethod
    def derive_tool_timeout(cls, max_registered: float | None) -> float:
        if max_registered is None:
            return cls.MIN_TOOL_TIMEOUT
        return max(cls.MIN_TOOL_TIMEOUT, max_registered + cls.TOOL_TIMEOUT_MARGIN)

    def __init__(self, idle_timeout: float, tool_timeout: float) -> None:
        if idle_timeout < 0:
            raise ValueError("stream_idle_timeout must be non-negative (0 disables idle checks)")
        if tool_timeout <= 0:
            raise ValueError("tool_execution_timeout must be positive")
        self._idle_timeout = idle_timeout
        self._tool_timeout = tool_timeout
        self._tools = 0

    def initial_timeout(self) -> float | None:
        return self._effective()

    def activity(self, timeout: asyncio.Timeout) -> None:
        self._reschedule(timeout)

    def tool_started(self, timeout: asyncio.Timeout) -> None:
        self._tools += 1
        self._reschedule(timeout)

    def tool_finished(self, timeout: asyncio.Timeout) -> None:
        self._tools = max(0, self._tools - 1)
        self._reschedule(timeout)

    def _effective(self) -> float | None:
        if self._tools > 0:
            return self._tool_timeout
        return self._idle_timeout if self._idle_timeout > 0 else None

    def _reschedule(self, timeout: asyncio.Timeout) -> None:
        if timeout.expired():
            # The stream timeout already fired (or its context exited): a tool
            # dispatch finishing after the terminal transition must not raise.
            return
        effective = self._effective()
        deadline = None if effective is None else asyncio.get_running_loop().time() + effective
        try:
            timeout.reschedule(deadline)
        except RuntimeError:
            # Timeout finished between the check and reschedule (terminal close
            # raced the dispatch completion); nothing left to guard.
            pass
