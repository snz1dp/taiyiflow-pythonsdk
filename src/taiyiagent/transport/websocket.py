from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urlsplit, urlunsplit

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedError

from ..errors import ProtocolError, TransportError, redact
from ..models import ChatRequest, StreamEvent, describe_close
from .rest import path_segment

if TYPE_CHECKING:
    from ..otel import OtelIntegration


class StreamConnectionError(TransportError):
    pass


class StreamClosedError(TransportError):
    def __init__(self, message: str, close_code: int) -> None:
        super().__init__(message)
        self.close_code = close_code


class WebSocketStreamClient:
    def __init__(
        self,
        base_url: str,
        access_token: Callable[[], str],
        flow_id: str,
        *,
        credential_headers: Mapping[str, str] | None = None,
        connect_timeout: float = 10.0,
        max_queue: int = 1024,
    ) -> None:
        self._url = self._build_url(base_url, access_token, flow_id)
        self._flow_id = flow_id
        self._access_token = access_token
        self._headers = dict(credential_headers or {})
        self._connect_timeout = connect_timeout
        self._max_queue = max_queue
        # Optional OpenTelemetry wiring (taiyiagent.otel.setup); core never imports otel.
        self._otel: OtelIntegration | None = None

    async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        otel = self._otel
        connect_span = (
            otel.start_span("ws.connect", {"flow_id": self._flow_id}) if otel is not None else None
        )
        # 对齐协同 WS 的 R5 修复（Java CollaborationPlugin 同源）：生产网关
        # （慧码至一 AI 服务融合网关 ssoauth）对 WS 握手只认 Authorization: Bearer
        # 头，不消费 __TOKEN__ query。对话 WS 同样携带 Bearer 头；令牌每次连接
        # 只取一次，URL query 与 Bearer 头共用同一快照，重连不缓存过期凭证。
        # 显式 credential_headers 的 Authorization 优先（与协同 WS 一致）。
        headers = dict(self._headers)
        token = self._access_token()
        if token:
            headers.setdefault("Authorization", f"Bearer {token}")
        try:
            websocket = await connect(
                self._url(token),
                additional_headers=headers,
                open_timeout=self._connect_timeout,
                close_timeout=self._connect_timeout,
                max_queue=self._max_queue,
            )
        except Exception as exc:
            if otel is not None and connect_span is not None:
                otel.end_span(connect_span, exc)
            raise StreamConnectionError(redact(exc)) from exc
        if otel is not None and connect_span is not None:
            otel.end_span(connect_span)

        try:
            await websocket.send(json.dumps(request.to_wire(), separators=(",", ":")))
            async for message in websocket:
                if isinstance(message, bytes):
                    continue
                yield _parse_event(message)
        except ConnectionClosedError as exc:
            code = exc.rcvd.code if exc.rcvd else exc.code
            reason = exc.rcvd.reason if exc.rcvd else None
            raise StreamClosedError(describe_close(code, reason), code) from exc
        finally:
            await websocket.close()

    @staticmethod
    def _build_url(
        base_url: str,
        access_token: Callable[[], str],
        flow_id: str,
    ) -> Callable[[str | None], str]:
        parsed = urlsplit(base_url if "://" in base_url else f"wss://{base_url}")
        scheme = {"http": "ws", "https": "wss"}.get(parsed.scheme, parsed.scheme)
        if scheme not in {"ws", "wss"}:
            raise ValueError("base_url must use http(s) or ws(s)")
        path = parsed.path.rstrip("/") + f"/api/v1/run/{path_segment(flow_id)}/websocket"

        def build(token: str | None = None) -> str:
            query = urlencode({"__TOKEN__": access_token() if token is None else token})
            return urlunsplit((scheme, parsed.netloc, path, query, ""))

        return build


def _parse_event(message: str | dict[str, Any]) -> StreamEvent:
    try:
        value = json.loads(message) if isinstance(message, str) else message
        if not isinstance(value, dict):
            raise ValueError("event envelope must be an object")
        return StreamEvent.model_validate(value)
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        raise ProtocolError("Failed to parse WebSocket stream event") from exc
