from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote, urlencode
from uuid import uuid4

import httpx

from ..errors import ApiError, ConfigurationError, TransportError
from ..models import AgentLoopControlResult, ResumableCheckpoint

TokenProvider = Callable[[], str]
UnauthorizedHandler = Callable[[], Awaitable[None]]

_LOGIN_HINT = "，请更新凭证或检查 persistentToken 换牌配置"
LOGIN_PAGE_DETAIL = "凭证已失效（网关返回登录页）" + _LOGIN_HINT
LOGIN_REDIRECT_DETAIL = "凭证已失效（网关重定向至登录页）" + _LOGIN_HINT
LOGIN_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
DEFAULT_LOGIN_PATH_PATTERNS: tuple[str, ...] = ("/login",)


def normalize_login_path_patterns(patterns: Sequence[str] | None) -> tuple[str, ...]:
    """Declared patterns replace the default; blank entries are dropped and an
    all-blank declaration falls back to the default."""
    if patterns is None:
        return DEFAULT_LOGIN_PATH_PATTERNS
    normalized = tuple(item.strip().lower() for item in patterns if item.strip())
    return normalized or DEFAULT_LOGIN_PATH_PATTERNS


def is_login_redirect(
    response: httpx.Response,
    *,
    base_url: str = "",
    login_path_patterns: Sequence[str] = DEFAULT_LOGIN_PATH_PATTERNS,
) -> bool:
    """A 3xx whose Location targets a login page (Java XD-B2). Redirects to
    other paths, such as the backend's 307 slash normalisation, stay the
    caller's raw status and never trigger a credential refresh."""
    if response.status_code not in LOGIN_REDIRECT_STATUSES:
        return False
    location = response.headers.get("location")
    if not location or not location.strip():
        return False
    try:
        url = httpx.URL(location)
        if base_url:
            url = httpx.URL(base_url).join(url)
        path = url.path.lower()
    except (httpx.InvalidURL, ValueError):
        return False
    return any(pattern in path for pattern in normalize_login_path_patterns(login_path_patterns))


def is_login_page(
    response: httpx.Response,
    *,
    json_expected: bool = True,
    base_url: str = "",
    login_path_patterns: Sequence[str] = DEFAULT_LOGIN_PATH_PATTERNS,
) -> bool:
    """A response an authenticated API call never legitimately gets: the
    gateway's redirect to its login page, or, on a JSON call, a 2xx body that is
    not a JSON object/array (the gateway serving its login page directly). An
    empty body is not a login page: it stays the caller's no-content result."""
    if is_login_redirect(response, base_url=base_url, login_path_patterns=login_path_patterns):
        return True
    if not json_expected or not 200 <= response.status_code < 300:
        return False
    if not response.content.strip():
        return False
    return not _is_json_payload(response.content)


def _is_json_payload(content: bytes) -> bool:
    text = content.lstrip()
    if not text or text[:1] not in (b"{", b"["):
        return False
    try:
        json.loads(text)
    except (ValueError, UnicodeDecodeError):
        return False
    return True


def path_segment(value: str) -> str:
    return quote(value, safe="")


def _multipart_text(value: str) -> str:
    return value.replace("\\", "_").replace('"', "_").replace("\r", "_").replace("\n", "_")


async def _multipart_body(
    boundary: str,
    fields: Mapping[str, Any],
    field_name: str,
    filename: str,
    content_type: str,
    content: AsyncIterator[bytes],
) -> AsyncIterator[bytes]:
    delimiter = f"--{boundary}\r\n".encode()
    for name, value in fields.items():
        yield delimiter
        disposition = f'Content-Disposition: form-data; name="{_multipart_text(str(name))}"'
        yield f"{disposition}\r\n\r\n".encode()
        yield value if isinstance(value, bytes) else str(value).encode()
        yield b"\r\n"
    yield delimiter
    yield (
        f'Content-Disposition: form-data; name="{_multipart_text(field_name)}"; '
        f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'
    ).encode()
    async for chunk in content:
        yield chunk
    yield f"\r\n--{boundary}--\r\n".encode()


def append_query(path: str, parameters: Mapping[str, Any]) -> str:
    items: list[tuple[str, Any]] = []
    for key in sorted(parameters):
        value = parameters[key]
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            items.extend((key, item) for item in value if item is not None)
        else:
            items.append((key, value))
    if not items:
        return path
    return path + ("&" if "?" in path else "?") + urlencode(items)


class RestClient:
    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        *,
        access_token: TokenProvider | None = None,
        timeout: float = 30.0,
        credential_headers: Mapping[str, str] | None = None,
        client: httpx.AsyncClient | None = None,
        on_unauthorized: UnauthorizedHandler | None = None,
        login_path_patterns: Sequence[str] | None = None,
    ) -> None:
        if not base_url.strip():
            raise ConfigurationError("base_url is required")
        if access_token is None and api_key is None:
            raise ConfigurationError("api_key or access_token is required")
        if timeout <= 0:
            raise ConfigurationError("timeout must be positive")
        self.base_url = base_url.rstrip("/")
        self.login_path_patterns = normalize_login_path_patterns(login_path_patterns)
        self._access_token = access_token or (lambda: api_key or "")
        self._credential_headers = dict(credential_headers or {})
        self._on_unauthorized = on_unauthorized
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=timeout),
            follow_redirects=False,
        )

    @property
    def headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        token = self._access_token()
        if token.strip():
            headers["Authorization"] = f"Bearer {token}"
        headers.update(self._credential_headers)
        return headers

    async def get(self, path: str, *, params: Mapping[str, Any] | None = None) -> Any:
        return await self.request("GET", path, params=params)

    async def get_anonymous(self, path: str, *, params: Mapping[str, Any] | None = None) -> Any:
        return await self.request("GET", path, params=params, _anonymous=True)

    async def get_bytes(self, path: str, *, params: Mapping[str, Any] | None = None) -> bytes:
        response = await self._send("GET", path, params=params, _login_redirect_check=True)
        return response.content

    async def post(
        self,
        path: str,
        body: Any = None,
        *,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        return await self.request("POST", path, json=body, params=params)

    async def post_form(self, path: str, form: Mapping[str, Any]) -> Any:
        return await self.request("POST", path, data=dict(form))

    async def patch(self, path: str, body: Any = None) -> Any:
        return await self.request("PATCH", path, json=body)

    async def delete(self, path: str) -> Any:
        return await self.request("DELETE", path)

    async def post_multipart(
        self,
        path: str,
        *,
        fields: Mapping[str, Any],
        field_name: str,
        filename: str,
        content: bytes | Callable[[], AsyncIterator[bytes]],
        content_type: str = "application/octet-stream",
    ) -> Any:
        safe_filename = _multipart_text(filename)
        safe_content_type = content_type.replace("\r", "").replace("\n", "")
        if isinstance(content, bytes):
            return await self.request(
                "POST",
                path,
                data=dict(fields),
                files={field_name: (safe_filename, content, safe_content_type)},
            )
        boundary = f"taiyiagent-{uuid4().hex}"
        return await self.request(
            "POST",
            path,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            _content_factory=lambda: _multipart_body(
                boundary, fields, field_name, safe_filename, safe_content_type, content()
            ),
        )

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self._send(method, path, _login_page_check=True, **kwargs)
        if not response.content.strip():
            return {}
        try:
            return response.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise TransportError(f"Expected JSON response for {method} {path}") from exc

    async def request_raw(
        self,
        method: str,
        path: str,
        *,
        raise_for_status: bool = True,
        **kwargs: Any,
    ) -> httpx.Response:
        return await self._send(method, path, _raise_for_status=raise_for_status, **kwargs)

    async def get_raw(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        request_timeout: float | None = None,
        raise_for_status: bool = True,
    ) -> httpx.Response:
        return await self.request_raw(
            "GET",
            path,
            params=params,
            timeout=request_timeout,
            raise_for_status=raise_for_status,
        )

    async def post_raw(
        self,
        path: str,
        body: Any = None,
        *,
        request_timeout: float | None = None,
        raise_for_status: bool = True,
    ) -> httpx.Response:
        return await self.request_raw(
            "POST",
            path,
            json=body,
            timeout=request_timeout,
            raise_for_status=raise_for_status,
        )

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        extra_headers = dict(kwargs.pop("headers", {}))
        raise_for_status = bool(kwargs.pop("_raise_for_status", True))
        anonymous = bool(kwargs.pop("_anonymous", False))
        content_factory = kwargs.pop("_content_factory", None)
        # Only JSON calls treat a non-JSON 2xx body as a login page: a raw
        # download may legitimately be HTML. A login redirect is abnormal on
        # JSON calls and downloads; raw callers keep the gateway's status.
        login_page_check = bool(kwargs.pop("_login_page_check", False))
        redirect_check = bool(kwargs.pop("_login_redirect_check", False))
        redirect_check = login_page_check or redirect_check
        if kwargs.get("timeout") is None:
            kwargs.pop("timeout", None)
        for attempt in range(2):
            base_headers = {"Accept": "application/json"} if anonymous else self.headers
            attempt_kwargs = dict(kwargs)
            if content_factory is not None:
                attempt_kwargs["content"] = content_factory()
            try:
                response = await self._client.request(
                    method,
                    self._url(path),
                    headers=base_headers | extra_headers,
                    **attempt_kwargs,
                )
            except (httpx.HTTPError, OSError) as exc:
                raise TransportError(f"REST request failed: {method} {path}") from exc
            detail = self._login_surface_detail(
                response, json_expected=login_page_check, redirect=redirect_check
            )
            if detail is not None:
                if self._on_unauthorized and attempt == 0 and not anonymous:
                    await self._on_unauthorized()
                    continue
                raise ApiError(401, {"detail": detail}, method=method, path=path)
            if (
                response.status_code == 401
                and self._on_unauthorized
                and attempt == 0
                and not anonymous
            ):
                await self._on_unauthorized()
                continue
            if raise_for_status:
                self._raise_for_status(response, method, path)
            return response
        raise AssertionError("unreachable")

    @asynccontextmanager
    async def stream(
        self,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> AsyncIterator[httpx.Response]:
        extra_headers = dict(kwargs.pop("headers", {}))
        for attempt in range(2):
            context = self._client.stream(
                method,
                self._url(path),
                headers=self.headers | extra_headers,
                **kwargs,
            )
            try:
                response = await context.__aenter__()
            except (httpx.HTTPError, OSError) as exc:
                await context.__aexit__(None, None, None)
                raise TransportError(f"Stream request failed: {method} {path}") from exc
            try:
                detail = self._login_surface_detail(response, json_expected=False, redirect=True)
                if detail is not None:
                    if self._on_unauthorized and attempt == 0:
                        await self._on_unauthorized()
                        continue
                    raise ApiError(401, {"detail": detail}, method=method, path=path)
                if response.status_code == 401 and self._on_unauthorized and attempt == 0:
                    await self._on_unauthorized()
                    continue
                if not 200 <= response.status_code < 300:
                    body = await _read_limited(response)
                    raise ApiError(
                        response.status_code,
                        _parse_detail(body),
                        method=method,
                        path=path,
                        headers=response.headers,
                    )
                yield response
                return
            finally:
                await context.__aexit__(None, None, None)
        raise AssertionError("unreachable")

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _url(self, path: str) -> str:
        return path if path.startswith(("http://", "https://")) else self.base_url + path

    def _login_surface_detail(
        self, response: httpx.Response, *, json_expected: bool, redirect: bool
    ) -> str | None:
        if redirect and is_login_redirect(
            response,
            base_url=self.base_url,
            login_path_patterns=self.login_path_patterns,
        ):
            return LOGIN_REDIRECT_DETAIL
        if is_login_page(response, json_expected=json_expected):
            return LOGIN_PAGE_DETAIL
        return None

    @staticmethod
    def _raise_for_status(response: httpx.Response, method: str, path: str) -> None:
        if 200 <= response.status_code < 300:
            return
        raise ApiError(
            response.status_code,
            _parse_detail(response.content[: 64 * 1024]),
            method=method,
            path=path,
            headers=response.headers,
        )


async def _read_limited(response: httpx.Response) -> bytes:
    chunks = bytearray()
    async for chunk in response.aiter_bytes():
        chunks.extend(chunk[: 64 * 1024 - len(chunks)])
        if len(chunks) >= 64 * 1024:
            break
    return bytes(chunks)


def _parse_detail(body: bytes) -> Any:
    if not body.strip():
        return None
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body.decode("utf-8", errors="replace")[:4096]
    return parsed.get("detail") if isinstance(parsed, dict) and "detail" in parsed else parsed


class ExecutionController:
    def __init__(self, rest: RestClient, client_id: str, device_id: str | None = None) -> None:
        if not client_id.strip():
            raise ConfigurationError("client_id is required")
        self._rest = rest
        self._client_id = client_id
        self._device_id = device_id

    async def pause(self, session_id: str, run_id: str | None) -> AgentLoopControlResult:
        body = self._control_body(session_id, run_id)
        body["client_id"] = self._client_id
        if self._device_id:
            body["device_id"] = self._device_id
        response = await self._rest.post(self._control_path(session_id, "pause"), body)
        return AgentLoopControlResult.model_validate(response)

    async def cancel(self, session_id: str, run_id: str | None) -> AgentLoopControlResult:
        response = await self._rest.post(
            self._control_path(session_id, "cancel"),
            self._control_body(session_id, run_id),
        )
        return AgentLoopControlResult.model_validate(response)

    async def list_resumable(
        self,
        flow_id: str | None = None,
        session_id: str | None = None,
    ) -> list[ResumableCheckpoint]:
        # Omit unset filters: the backend treats an empty flow_id as a literal
        # filter (flow_id == "") and returns no checkpoints.
        params: dict[str, Any] = {
            "client_id": self._client_id,
            "device_id": self._device_id,
        }
        if flow_id:
            params["flow_id"] = flow_id
        if session_id:
            params["session_id"] = session_id
        response = await self._rest.get("/api/v1/run/checkpoints/resumable", params=params)
        if not isinstance(response, list):
            raise TransportError("Resumable checkpoint response must be an array")
        return [ResumableCheckpoint.model_validate(item) for item in response]

    @staticmethod
    def _control_body(session_id: str, run_id: str | None) -> dict[str, Any]:
        if not session_id.strip():
            raise ConfigurationError("session_id is required")
        return {"run_id": run_id or None, "request_id": str(uuid4())}

    @staticmethod
    def _control_path(session_id: str, operation: str) -> str:
        return f"/api/v1/run/sessions/{path_segment(session_id)}/{operation}"
