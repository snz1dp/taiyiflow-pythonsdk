"""Phase 25.1/25.2: principal credential, auth base URL and handshake identity
(Java 17b8921 WorkerAuth / CollaborationPlugin / DigitalWorkerMain)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx

from taiyiagent.collaboration import CollaborationPlugin
from taiyiagent.collaboration.client import WORKER_CAPABILITIES
from taiyiagent.errors import ConfigurationError
from taiyiagent.worker import AuthType, WorkerAuth, WorkerConfig

from .test_collaboration import FakeWebSocket, wait_until
from .test_worker_auth import MemoryCredentialStore

SSO = "https://sso.example.test/prefix/xeai"
BUSINESS = "https://business.example.test"


def test_principal_credential_overlay_and_headers() -> None:
    auth = WorkerAuth.api_key("secret").with_principal_credential("  TYAC-abc123  ")
    assert auth.principal_credential == "TYAC-abc123"
    assert auth.principal_credential_headers() == {"X-Taiyi-Principal-Credential": "TYAC-abc123"}
    assert not auth.human_account
    # Overlay without a credential keeps the account form untouched.
    assert WorkerAuth.api_key("secret").principal_credential_headers() == {}


@pytest.mark.parametrize("value", ["abc", "bearer xyz", "token-value"])
def test_principal_credential_rejects_other_forms_without_echoing(value: str) -> None:
    auth = WorkerAuth.api_key("secret")
    with pytest.raises(ConfigurationError) as raised:
        auth.with_principal_credential(value)
    assert "tyac-" in str(raised.value)
    assert value not in str(raised.value)
    assert auth.principal_credential is None


@pytest.mark.asyncio
@respx.mock
async def test_persistent_auth_exchanges_at_auth_base_url_and_refreshes_there() -> None:
    """auth_base_url is the xeai service's own URL (it ends with /xeai): the
    exchange appends only the routes under it, for the first exchange and every
    later refresh."""
    seen_hosts: list[str] = []

    def salt(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host + request.url.path)
        return httpx.Response(200, json={"code": 0, "data": {"ticket": "t", "value": "salt"}})

    def sso(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host + request.url.path)
        return httpx.Response(200, json={"code": 0, "data": {"access_token": "jwt-1"}})

    respx.get(SSO + "/sso/salt").mock(side_effect=salt)
    respx.post(SSO + "/sso").mock(side_effect=sso)
    auth = WorkerAuth.persistent_token(
        "pt-1", "device-1", MemoryCredentialStore(), http_client=httpx.AsyncClient()
    )
    try:
        await auth.authenticate(BUSINESS + "/api/", SSO + "/")
        assert auth.access_token() == "jwt-1"
        assert await auth.refresh() is True
        assert seen_hosts == [
            "sso.example.test/prefix/xeai/sso/salt",
            "sso.example.test/prefix/xeai/sso",
        ] * 2
        # The signature covers device_id + salt value.
        body = parse_qs(respx.post(SSO + "/sso").calls[0].request.content.decode())
        expected = base64.b64encode(hashlib.sha256(b"device-1salt").digest()).decode()
        assert body["sign"] == [expected]
    finally:
        await auth.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_persistent_auth_without_auth_base_url_uses_xeai_at_the_origin() -> None:
    """Unset auth_base_url means xeai sits at the origin of base_url, not under
    the business channel's path."""
    seen_paths: list[str] = []

    def sso(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        return httpx.Response(200, json={"code": 0, "data": {"access_token": "jwt-1"}})

    def salt(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        return httpx.Response(200, json={"code": 0, "data": {"ticket": "t", "value": "salt"}})

    respx.post("https://business.example.test/xeai/sso").mock(side_effect=sso)
    respx.get("https://business.example.test/xeai/sso/salt").mock(side_effect=salt)
    auth = WorkerAuth.persistent_token(
        "pt-1", "device-1", MemoryCredentialStore(), http_client=httpx.AsyncClient()
    )
    try:
        await auth.authenticate(BUSINESS + "/taiyi/composer")
        assert auth.access_token() == "jwt-1"
        assert seen_paths == ["/xeai/sso/salt", "/xeai/sso"]
    finally:
        await auth.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_static_auth_ignores_auth_base_url() -> None:
    auth = WorkerAuth.api_key("secret")
    await auth.authenticate(BUSINESS, SSO)
    assert auth.access_token() == "secret"
    assert not any(route.called for route in respx.routes)  # type: ignore[attr-defined]


def _write_config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "worker.yml"
    path.write_text(body, encoding="utf-8")
    return path


def test_config_loads_principal_credential_base_url_and_client_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = WorkerConfig.load(
        _write_config(
            tmp_path,
            f"""
base-url: {BUSINESS}
auth-base-url: {SSO}
collaboration-client-type: assistant
auth:
  type: API_KEY
  token-secret: TAIYI_API_KEY
  principal-credential-secret: TAIYI_PRINCIPAL_SECRET
identity:
  worker-id: worker-1
  display-name: Worker
  principal-id: principal-configured
workspace: {tmp_path / "workspace"}
""",
        )
    )
    monkeypatch.setenv("TAIYI_API_KEY", "account-key")
    assert config.auth_base_url == SSO
    assert config.collaboration_client_type == "assistant"
    assert config.identity.principal_id == "principal-configured"
    auth = config.create_auth(
        {"TAIYI_API_KEY": "account-key", "TAIYI_PRINCIPAL_SECRET": "tyac-from-env"}
    )
    assert auth.access_token() == "account-key"
    assert auth.principal_credential == "tyac-from-env"
    assert config.auth.type is AuthType.API_KEY


def test_config_loads_login_path_patterns(tmp_path: Path) -> None:
    def load(extra: str) -> WorkerConfig:
        return WorkerConfig.load(
            _write_config(
                tmp_path,
                f"""
base-url: {BUSINESS}
{extra}
auth:
  type: API_KEY
  token-secret: TAIYI_API_KEY
identity:
  worker-id: worker-1
  display-name: Worker
workspace: {tmp_path / "workspace"}
""",
            )
        )

    # a declared list replaces the built-in "/login"; unset keeps the default
    assert load("login-path-patterns:\n  - /sso/auth\n  - ' '").login_path_patterns == (
        "/sso/auth",
    )
    assert load("").login_path_patterns == ()


def test_config_principal_credential_secret_must_exist(tmp_path: Path) -> None:
    config = WorkerConfig.load(
        _write_config(
            tmp_path,
            f"""
base-url: {BUSINESS}
auth:
  type: API_KEY
  token-secret: TAIYI_API_KEY
  principal-credential-secret: TAIYI_MISSING_PRINCIPAL
identity:
  worker-id: worker-1
workspace: {tmp_path / "workspace"}
""",
        )
    )
    with pytest.raises(ConfigurationError, match="TAIYI_MISSING_PRINCIPAL"):
        config.create_auth({"TAIYI_API_KEY": "account-key", "TAIYI_MISSING_PRINCIPAL": " "})


@pytest.mark.parametrize("value", ["desktop", "AGENTBOT"])
def test_config_rejects_unknown_collaboration_client_type(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigurationError, match="collaboration-client-type"):
        WorkerConfig.load(
            _write_config(
                tmp_path,
                f"""
base-url: {BUSINESS}
collaboration-client-type: {value}
auth:
  type: API_KEY
  token-secret: TAIYI_API_KEY
identity:
  worker-id: worker-1
workspace: {tmp_path / "workspace"}
""",
            )
        )


def test_config_persistent_token_overlays_principal_credential(tmp_path: Path) -> None:
    config = WorkerConfig.load(
        _write_config(
            tmp_path,
            f"""
base-url: {BUSINESS}
auth:
  type: PERSISTENT_TOKEN
  device-id: device-1
  principal-credential-secret: TAIYI_PRINCIPAL_SECRET
  credential-file: {tmp_path / "cred.bin"}
  key-file: {tmp_path / "key.bin"}
identity:
  worker-id: worker-1
workspace: {tmp_path / "workspace"}
""",
        )
    )
    assert config.auth.type is AuthType.PERSISTENT_TOKEN
    auth = config.create_auth({"TAIYI_PRINCIPAL_SECRET": "tyac-abc"})
    assert auth.human_account
    assert auth.principal_credential == "tyac-abc"
    assert isinstance(auth, WorkerAuth)


@pytest.mark.asyncio
async def test_handshake_client_type_capabilities_and_ready_principal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    websocket = FakeWebSocket()
    captured: list[str] = []
    ready = asyncio.Event()

    async def connect(url: str, **kwargs: Any) -> FakeWebSocket:
        captured.append(url)
        return websocket

    monkeypatch.setattr("taiyiagent.collaboration.client.connect", connect)
    plugin = CollaborationPlugin(
        "https://platform.example.test",
        api_key="token-1",
        client_id="client-1",
        client_type="agentbot",
        reconnect_delay=0.01,
        max_reconnect_delay=0.02,
    )
    plugin.on_connection_ready(lambda payload: ready.set())
    assert plugin.principal_id is None
    await plugin.start()
    await wait_until(lambda: len(captured) == 1)
    query = parse_qs(urlsplit(captured[0]).query)
    assert query["client-type"] == ["agentbot"]
    assert query["capabilities"] == [WORKER_CAPABILITIES]
    assert "task.todo.v1" in query["capabilities"][0]

    websocket.feed("connection.ready", {"principal_id": "principal-1"})
    await asyncio.wait_for(ready.wait(), 1)
    assert plugin.principal_id == "principal-1"
    ready.clear()
    websocket.feed("connection.ready", {})
    await asyncio.wait_for(ready.wait(), 1)
    assert plugin.principal_id == "principal-1"  # a frame without the id keeps the last
    await plugin.aclose()


def test_handshake_default_client_type_and_rejects_unknown() -> None:
    def plugin(**overrides: Any) -> CollaborationPlugin:
        values: dict[str, Any] = {
            "base_url": "https://x.test",
            "api_key": "k",
            "client_id": "client-1",
        }
        values.update(overrides)
        return CollaborationPlugin(**values)

    assert plugin()._client_type == "text"
    with pytest.raises(ConfigurationError, match="client_type"):
        plugin(client_type="desktop")
