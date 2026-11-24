from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from typing import cast

from ..errors import ConfigurationError
from ..transport import JsonObject

log = logging.getLogger(__name__)

StatusProvider = Callable[[], JsonObject]

_HANDLE_TIMEOUT = 10.0
_REQUEST_LIMIT = 8192


class HealthServer:
    """Minimal HTTP endpoint that answers ``GET /health`` from a status provider."""

    def __init__(self, status: StatusProvider, *, host: str = "127.0.0.1", port: int = 0) -> None:
        if not 0 <= port <= 65535:
            raise ConfigurationError("Health check port must be between 0 and 65535")
        if not host.strip():
            raise ConfigurationError("Health check host must not be blank")
        self._status = status
        self._host = host
        self._requested_port = port
        self._server: asyncio.AbstractServer | None = None

    @property
    def port(self) -> int | None:
        server = self._server
        if server is None:
            return None
        sockets = [sock.getsockname() for sock in cast(asyncio.Server, server).sockets or ()]
        address = sockets[0] if sockets else None
        return int(address[1]) if address else None

    async def start(self) -> None:
        if self._server is not None:
            raise ConfigurationError("Health server can only be started once")
        self._server = await asyncio.start_server(
            self._handle, self._host, self._requested_port, limit=_REQUEST_LIMIT
        )
        log.info("Health check listening on http://%s:%s/health", self._host, self.port)

    async def aclose(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
            await server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(_HANDLE_TIMEOUT):
                try:
                    head = await reader.readuntil(b"\r\n\r\n")
                except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
                    return
                method, _, target = head.split(b"\r\n", 1)[0].decode("latin-1").partition(" ")
                if method == "GET" and target.partition(" ")[0] in {"/health", "/health/"}:
                    self._write(writer, 200, self._status())
                else:
                    self._write(writer, 404, {"error": "not found"})
                await writer.drain()
        except (TimeoutError, ConnectionError):
            return
        finally:
            writer.close()

    @staticmethod
    def _write(writer: asyncio.StreamWriter, code: int, payload: JsonObject) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        reason = "OK" if code == 200 else "Not Found"
        writer.write(
            (
                f"HTTP/1.1 {code} {reason}\r\n"
                "Content-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Cache-Control: no-store\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            + body
        )
