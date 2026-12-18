import asyncio
import base64
import hashlib
import os
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from taiyiagent.errors import ApiError, AuthenticationError, ConfigurationError
from taiyiagent.models import RecoveryPolicy
from taiyiagent.transport.rest import LOGIN_PAGE_DETAIL, RestClient
from taiyiagent.worker import (
    ApprovalChannel,
    AuthType,
    DigitalWorker,
    EncryptedFileCredentialStore,
    PersistentCredentials,
    WorkerAuth,
    WorkerConfig,
    WorkerIdentity,
    WorkerRole,
)
from taiyiagent.worker import auth as auth_module
from taiyiagent.worker.worker import default_device_name


class MemoryCredentialStore:
    def __init__(self, credentials: PersistentCredentials | None = None) -> None:
        self.credentials = credentials
        self.clear_calls = 0

    def load(self) -> PersistentCredentials | None:
        return self.credentials

    def save(self, credentials: PersistentCredentials) -> None:
        self.credentials = credentials

    def clear(self) -> None:
        self.credentials = None
        self.clear_calls += 1


@pytest.mark.asyncio
@respx.mock
async def test_persistent_auth_exchanges_rotates_and_shares_refresh() -> None:
    sso_calls = 0
    forms: list[dict[str, list[str]]] = []
    salt_tokens: list[str] = []

    def salt(request: httpx.Request) -> httpx.Response:
        salt_tokens.append(request.url.params["persistent_token"])
        return httpx.Response(
            200,
            json={"code": 0, "data": {"ticket": "ticket", "value": "salt"}},
        )

    def sso(request: httpx.Request) -> httpx.Response:
        nonlocal sso_calls
        sso_calls += 1
        forms.append(parse_qs(request.content.decode()))
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "access_token": f"access-{sso_calls}",
                    **({"persistent_token": "rotated"} if sso_calls == 1 else {}),
                },
            },
        )

    respx.get("https://example.test/xeai/sso/salt").mock(side_effect=salt)
    respx.post("https://example.test/xeai/sso").mock(side_effect=sso)
    store = MemoryCredentialStore()
    auth = WorkerAuth.persistent_token("persistent-/+?=初始", "device-1", store)
    await auth.authenticate("https://example.test")
    assert auth.access_token() == "access-1"
    assert store.credentials == PersistentCredentials("rotated", "device-1", "access-1")
    expected = base64.b64encode(hashlib.sha256(b"device-1salt").digest()).decode()
    assert forms[0]["sign"] == [expected]
    assert forms[0]["persistent_token"] == ["persistent-/+?=初始"]

    release = asyncio.Event()

    async def operation() -> str:
        token = auth.access_token()
        if token == "access-1":
            await release.wait()
            raise ApiError(401)
        return token

    pending = [asyncio.create_task(auth.execute_with_retry(operation)) for _ in range(8)]
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.gather(*pending) == ["access-2"] * 8
    assert sso_calls == 2
    assert salt_tokens == ["persistent-/+?=初始", "rotated"]
    assert forms[1]["persistent_token"] == ["rotated"]
    await auth.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_sso_ticket_bootstraps_its_own_persistent_token_then_refreshes_with_it() -> None:
    bootstrap_forms: list[dict[str, list[str]]] = []
    persistent_forms: list[dict[str, list[str]]] = []
    issue_forms: list[dict[str, list[str]]] = []
    issue_auth: list[str] = []

    def sso(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode())
        if "websso_token" in form:
            bootstrap_forms.append(form)
            return httpx.Response(200, json={"code": 0, "data": {"access_token": "session-1"}})
        persistent_forms.append(form)
        return httpx.Response(200, json={"code": 0, "data": {"access_token": "access-2"}})

    def issue(request: httpx.Request) -> httpx.Response:
        issue_forms.append(parse_qs(request.content.decode()))
        issue_auth.append(request.headers["Authorization"])
        return httpx.Response(
            200, json={"code": 0, "data": {"ticket": "issued-persistent", "other": "x"}}
        )

    respx.post("https://example.test/xeai/sso").mock(side_effect=sso)
    respx.post("https://example.test/xeai/logged/persistent_token").mock(side_effect=issue)
    respx.get("https://example.test/xeai/sso/salt").mock(
        return_value=httpx.Response(
            200, json={"code": 0, "data": {"ticket": "salt", "value": "salt"}}
        )
    )
    store = MemoryCredentialStore()
    auth = WorkerAuth.sso_ticket(" one-time-ticket ", store)
    assert auth.human_account
    await auth.authenticate("https://example.test")
    assert bootstrap_forms == [{"websso_token": ["one-time-ticket"]}]
    assert issue_forms == [{"device_id": [auth.device_id]}]
    assert auth.device_id is not None
    assert len(auth.device_id) == 32
    assert issue_auth == ["Bearer session-1"]
    assert auth.access_token() == "session-1"
    assert store.credentials == (
        PersistentCredentials("issued-persistent", auth.device_id, "session-1")
    )

    async def rejected_once() -> str:
        if auth.access_token() == "session-1":
            raise ApiError(401)
        return auth.access_token()

    assert await auth.execute_with_retry(rejected_once) == "access-2"
    digest = hashlib.sha256((auth.device_id + "salt").encode()).digest()
    expected_sign = base64.b64encode(digest).decode()
    assert persistent_forms == [
        {
            "persistent_token": ["issued-persistent"],
            "salt_ticket": ["salt"],
            "sign": [expected_sign],
            "alg": ["SHA-256"],
        }
    ]
    assert store.credentials == (
        PersistentCredentials("issued-persistent", auth.device_id, "access-2")
    )
    await auth.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_sso_ticket_reuses_stored_credentials_and_never_touches_the_ticket() -> None:
    respx.post("https://example.test/xeai/sso").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"access_token": "access-2"}})
    )
    respx.get("https://example.test/xeai/sso/salt").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"ticket": "t", "value": "v"}})
    )
    issue = respx.post("https://example.test/xeai/logged/persistent_token")
    store = MemoryCredentialStore(PersistentCredentials("stored-persistent", "device-7", "stale"))
    auth = WorkerAuth.sso_ticket("one-time-ticket", store, device_id="ignored")
    await auth.authenticate("https://example.test")
    assert auth.device_id == "device-7"
    assert auth.access_token() == "access-2"
    assert not issue.called


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"code": 500, "data": "无效的Web单点登录令牌"}),
        httpx.Response(401, json={"code": 401}),
    ],
)
@respx.mock
async def test_sso_ticket_rejection_asks_to_export_the_deploy_config_again(
    response: httpx.Response,
) -> None:
    respx.post("https://example.test/xeai/sso").mock(return_value=response)
    issue = respx.post("https://example.test/xeai/logged/persistent_token")
    store = MemoryCredentialStore()
    auth = WorkerAuth.sso_ticket("one-time-ticket", store)
    with pytest.raises(AuthenticationError, match="重新导出部署配置"):
        await auth.authenticate("https://example.test")
    assert store.clear_calls == 0
    assert not issue.called
    await auth.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (
            httpx.Response(
                200, json={"code": 500, "data": "无效的Web单点登录令牌(ticket=one-time-ticket)"}
            ),
            "拒绝原因：code=500，无效的Web单点登录令牌(ticket=***)",
        ),
        (
            httpx.Response(403, json={"code": 403, "message": "forbidden"}),
            "拒绝原因：HTTP 403，code=403，forbidden",
        ),
        (httpx.Response(401, text="<html>denied</html>"), "拒绝原因：HTTP 401"),
    ],
)
@respx.mock
async def test_sso_ticket_rejection_reports_the_upstream_reason_with_the_ticket_masked(
    response: httpx.Response, reason: str
) -> None:
    respx.post("https://example.test/xeai/sso").mock(return_value=response)
    auth = WorkerAuth.sso_ticket("one-time-ticket", MemoryCredentialStore())
    with pytest.raises(AuthenticationError, match="重新导出部署配置") as error:
        await auth.authenticate("https://example.test")
    assert str(error.value) == f"部署票据无效或已过期，请在桌面端重新导出部署配置（{reason}）"
    assert "one-time-ticket" not in str(error.value)
    await auth.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_sso_ticket_bootstrap_failure_keeps_the_ticket_out_of_the_message() -> None:
    respx.post("https://example.test/xeai/sso").mock(
        side_effect=httpx.ConnectError("one-time-ticket")
    )
    store = MemoryCredentialStore()
    auth = WorkerAuth.sso_ticket("one-time-ticket", store)
    with pytest.raises(AuthenticationError, match="SSO ticket exchange failed") as error:
        await auth.authenticate("https://example.test")
    assert "one-time-ticket" not in str(error.value)
    await auth.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"code": 500, "data": "无效的持久登录令牌"}),
        httpx.Response(401, json={"code": 401}),
    ],
)
@respx.mock
async def test_sso_ticket_rejected_persistent_token_asks_to_export_again(
    response: httpx.Response,
) -> None:
    respx.get("https://example.test/xeai/sso/salt").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"ticket": "t", "value": "v"}})
    )
    respx.post("https://example.test/xeai/sso").mock(return_value=response)
    store = MemoryCredentialStore(PersistentCredentials("stored-persistent", "device-7", "stale"))
    auth = WorkerAuth.sso_ticket("one-time-ticket", store)
    with pytest.raises(AuthenticationError, match="登录凭证已失效"):
        await auth.authenticate("https://example.test")
    assert store.clear_calls == 1
    await auth.aclose()


@pytest.mark.asyncio
async def test_sso_ticket_without_a_ticket_or_stored_credentials_fails_clearly() -> None:
    auth = WorkerAuth.sso_ticket("  ", MemoryCredentialStore(), device_id="device-7")
    with pytest.raises(AuthenticationError, match="deploy ticket or stored credentials"):
        await auth.authenticate("https://example.test")
    await auth.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_persistent_auth_rejection_clears_but_server_error_preserves() -> None:
    respx.get("https://example.test/xeai/sso/salt").mock(
        return_value=httpx.Response(
            200, json={"code": 0, "data": {"ticket": "ticket", "value": "salt"}}
        )
    )
    sso = respx.post("https://example.test/xeai/sso").mock(
        side_effect=[
            httpx.Response(200, json={"code": 0, "data": {"access_token": "secret-access"}}),
            httpx.Response(503, json={"message": "persistent-secret"}),
            httpx.Response(401, json={"message": "persistent-secret"}),
        ]
    )
    store = MemoryCredentialStore()
    auth = WorkerAuth.persistent_token("persistent-secret", "device", store)
    await auth.authenticate("https://example.test")
    with pytest.raises(AuthenticationError) as unavailable:
        await auth.refresh()
    assert "persistent-secret" not in str(unavailable.value)
    assert "secret-access" not in str(unavailable.value)
    assert auth.access_token() == "secret-access"
    assert store.credentials is not None
    with pytest.raises(AuthenticationError) as rejected:
        await auth.refresh()
    assert "persistent-secret" not in str(rejected.value)
    assert auth.access_token() == ""
    assert store.credentials is None
    assert store.clear_calls == 1
    assert sso.call_count == 3
    await auth.aclose()


@pytest.mark.asyncio
async def test_static_auth_does_not_refresh_and_loads_stored_credentials() -> None:
    static = WorkerAuth.api_key("static-secret")
    assert await static.refresh() is False
    attempts = 0

    async def unauthorized() -> None:
        nonlocal attempts
        attempts += 1
        raise ApiError(401)

    with pytest.raises(ApiError):
        await static.execute_with_retry(unauthorized)
    assert attempts == 1
    stored = PersistentCredentials("persistent", "stored-device", "old-access")
    persistent = WorkerAuth.persistent_token("", "", MemoryCredentialStore(stored))
    assert persistent.device_id == "stored-device"
    assert persistent.access_token() == "old-access"
    await persistent.aclose()


def test_encrypted_store_round_trip_permissions_and_tamper_failure(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    store = EncryptedFileCredentialStore(
        tmp_path / "secure/credentials.bin",
        tmp_path / "secure/key.bin",
        workspace=workspace,
    )
    credentials = PersistentCredentials("persistent-secret", "device", "access-secret")
    store.save(credentials)
    first_ciphertext = (tmp_path / "secure/credentials.bin").read_bytes()
    assert store.load() == credentials
    store.save(credentials)
    assert first_ciphertext != (tmp_path / "secure/credentials.bin").read_bytes()
    assert repr(credentials) == "PersistentCredentials(<redacted>)"
    assert "persistent-secret" not in repr(credentials)
    if os.name == "posix":
        assert (tmp_path / "secure/credentials.bin").stat().st_mode & 0o777 == 0o600
        assert (tmp_path / "secure/key.bin").stat().st_mode & 0o777 == 0o600
    with (tmp_path / "secure/credentials.bin").open("ab") as output:
        output.write(b"tampered")
    with pytest.raises(AuthenticationError) as invalid:
        store.load()
    assert "persistent-secret" not in str(invalid.value)
    store.clear()
    assert store.load() is None


def test_encrypted_store_rejects_workspace_and_wrong_key(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        EncryptedFileCredentialStore(
            tmp_path / "workspace/credentials", tmp_path / "key", workspace=tmp_path / "workspace"
        )
    credentials = tmp_path / "secure/credentials"
    key = tmp_path / "secure/key"
    store = EncryptedFileCredentialStore(credentials, key)
    store.save(PersistentCredentials("persistent", "device", "access"))
    key.write_bytes(b"wrong-key")
    with pytest.raises(AuthenticationError):
        store.load()


def test_worker_config_loads_yaml_defaults_and_env_secret(tmp_path: Path) -> None:
    config_path = tmp_path / "worker.yml"
    config_path.write_text(
        f"""
base-url: https://example.test
auth:
  type: API_KEY
  token-secret: TAIYIFLOW_API_KEY
identity:
  worker-id: worker-1
  display-name: Test Worker
  abilities: [shell, files]
workspace: {tmp_path / "workspace"}
state-dir: {tmp_path / "state"}
outbox:
  max-entries: 20
  max-entry-bytes: 4096
  max-total-bytes: 65536
  max-retries: 5
recovery-policy: AUTO
permission-policy: CONFIRM
approval:
  channel: PLATFORM
execution:
  concurrency: 5
  connect-timeout: PT20S
tools:
  builtin-tools: true
  allowed-shell-commands: [git]
  media: true
  skills:
    enabled: true
    platform-enabled: true
    default-names: [demo]
    sync-mode: DISABLED
  browser:
    mode: REMOTE_CDP
    action-timeout: PT10S
    max-pages-per-session: 4
    remote-endpoint-secret: TAIYIFLOW_CDP_ENDPOINT
    remote-authorization-secret: TAIYIFLOW_CDP_AUTHORIZATION
extensions:
  identity-validator: example.PlatformIdentityValidator
  worker-registrar: example.IamWorkerRegistrar
  task-handler: example.BusinessTaskHandler
  task-reporter: example.BusinessTaskReporter
  hooks: [example.MetricsHook]
""",
        encoding="utf-8",
    )
    config = WorkerConfig.load(config_path)
    assert config.auth.type is AuthType.API_KEY
    assert config.identity.role is WorkerRole.COLLABORATION_WORKER
    assert config.recovery_policy is RecoveryPolicy.AUTO
    assert config.approval.channel is ApprovalChannel.PLATFORM
    assert config.execution.connect_timeout == 20
    assert config.execution.request_timeout == 30
    assert config.outbox.max_entries == 20
    assert config.outbox.max_retries == 5
    assert config.extensions.identity_validator == "example.PlatformIdentityValidator"
    assert config.tools.builtin_tools
    assert config.tools.allowed_shell_commands == ("git",)
    assert config.tools.skills.default_names == ("demo",)
    assert config.tools.browser.action_timeout == 10
    browser = config.tools.browser.create_settings(
        {
            "TAIYIFLOW_CDP_ENDPOINT": "wss://browser.example/cdp?token=private",
            "TAIYIFLOW_CDP_AUTHORIZATION": "Bearer private",
        }
    )
    assert browser.redacted_remote_host() == "wss://browser.example"
    assert "private" not in repr(browser)
    auth = config.create_auth({"TAIYIFLOW_API_KEY": "actual-secret"})
    assert auth.access_token() == "actual-secret"
    assert "actual-secret" not in repr(config)
    with pytest.raises(ConfigurationError, match="Secret is missing"):
        config.create_auth({})


def test_persistent_config_requires_separate_store_and_device_fallback(tmp_path: Path) -> None:
    config_path = tmp_path / "worker.yml"
    config_path.write_text(
        f"""
base-url: https://example.test
auth:
  type: PERSISTENT_TOKEN
  token-secret: TAIYIFLOW_PERSISTENT_TOKEN
  credential-file: {tmp_path / "secure/credentials"}
  key-file: {tmp_path / "secure/key"}
identity:
  worker-id: worker-1
  display-name: Worker
workspace: {tmp_path / "workspace"}
device-id: device-1
""",
        encoding="utf-8",
    )
    config = WorkerConfig.load(config_path)
    auth = config.create_auth({"TAIYIFLOW_PERSISTENT_TOKEN": "persistent"})
    assert isinstance(auth, WorkerAuth)
    assert auth.device_id == "device-1"
    assert auth.access_token() == ""


@pytest.mark.parametrize("value", ["", "   "])
def test_worker_rejects_a_blank_device_name_at_construction(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigurationError, match="device_name must not be blank"):
        DigitalWorker(
            base_url="https://example.test",
            auth=WorkerAuth.api_key("k"),
            workspace=tmp_path,
            identity=WorkerIdentity("worker-1", "Worker"),
            identity_validator=lambda *args: None,
            device_name=value,
        )


def test_config_loads_device_name(tmp_path: Path) -> None:
    config_path = tmp_path / "worker.yml"
    config_path.write_text(
        f"""
base-url: https://example.test
auth:
  type: API_KEY
  token-secret: TAIYIFLOW_API_KEY
identity:
  worker-id: worker-1
  display-name: Worker
  device-name: backend-worker-1
workspace: {tmp_path / "workspace"}
""",
        encoding="utf-8",
    )
    assert WorkerConfig.load(config_path).identity.device_name == "backend-worker-1"


def test_device_name_defaults_to_a_truncated_hostname(monkeypatch: pytest.MonkeyPatch) -> None:
    host = "主机-" + "x" * 80
    monkeypatch.setattr(socket, "gethostname", lambda: host)
    assert default_device_name() == host[:64]

    def unavailable() -> str:
        raise OSError("no hostname")

    monkeypatch.setattr(socket, "gethostname", unavailable)
    assert default_device_name() == "python-worker"
    monkeypatch.setattr(socket, "gethostname", lambda: "  ")
    assert default_device_name() == "python-worker"


def _login_page() -> httpx.Response:
    return httpx.Response(
        200, text="<html>系统登录 persistent-secret</html>", headers={"Content-Type": "text/html"}
    )


@pytest.mark.asyncio
@respx.mock
async def test_gateway_login_page_refreshes_once_through_the_401_path() -> None:
    respx.get("https://example.test/xeai/sso/salt").mock(
        return_value=httpx.Response(
            200, json={"code": 0, "data": {"ticket": "ticket", "value": "salt"}}
        )
    )
    sso = respx.post("https://example.test/xeai/sso").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"access_token": "access-2"}})
    )
    store = MemoryCredentialStore()
    auth = WorkerAuth.persistent_token("persistent-secret", "device", store)
    await auth.authenticate("https://example.test")
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _login_page() if calls["n"] == 1 else httpx.Response(200, json={"ok": True})

    respx.get("https://example.test/api/v1/thing").mock(side_effect=handler)
    client = RestClient(
        "https://example.test",
        access_token=auth.access_token,
        on_unauthorized=lambda: auth.refresh(),
    )
    try:
        assert await auth.execute_with_retry(lambda: client.get("/api/v1/thing")) == {"ok": True}
        assert sso.call_count == 2 and calls["n"] == 2
        assert auth.access_token() == "access-2"
    finally:
        await client.aclose()
        await auth.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_gateway_login_page_is_a_401_for_refreshless_credentials() -> None:
    route = respx.get("https://example.test/api/v1/thing").mock(return_value=_login_page())
    auth = WorkerAuth.api_key("token-secret")
    client = RestClient("https://example.test", access_token=auth.access_token)
    try:
        with pytest.raises(ApiError) as excinfo:
            await auth.execute_with_retry(lambda: client.get("/api/v1/thing"))
        assert excinfo.value.status_code == 401
        assert excinfo.value.detail == {"detail": LOGIN_PAGE_DETAIL}
        assert route.call_count == 1
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    "abnormal",
    [
        pytest.param(_login_page(), id="login-page"),
        pytest.param(httpx.Response(200, text="not json"), id="non-json-2xx"),
        pytest.param(
            httpx.Response(200, text='{"broken"', headers={"Content-Type": "application/json"}),
            id="broken-json-2xx",
        ),
        pytest.param(httpx.Response(302, headers={"Location": "/login"}), id="redirect"),
    ],
)
@pytest.mark.asyncio
@respx.mock
async def test_abnormal_exchange_response_is_an_authentication_error(
    abnormal: httpx.Response,
) -> None:
    salt = respx.get("https://example.test/xeai/sso/salt").mock(return_value=abnormal)
    store = MemoryCredentialStore()
    auth = WorkerAuth.persistent_token("persistent-secret", "device", store)
    with pytest.raises(AuthenticationError) as excinfo:
        await auth.authenticate("https://example.test")
    assert str(excinfo.value) == LOGIN_PAGE_DETAIL
    assert "persistent-secret" not in str(excinfo.value)
    assert salt.call_count == 1
    assert store.clear_calls == 0
    await auth.aclose()


# --- rs256_private_key: worker signs its own 5-minute gateway token ----------

_PRIVATE_KEY_APP_TOKEN = "app-token-1"


def _rsa_private_key(
    fmt: serialization.PrivateFormat = serialization.PrivateFormat.PKCS8,
) -> tuple[str, rsa.RSAPublicKey]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, fmt, serialization.NoEncryption())
    return pem.decode(), key.public_key()


def _freeze_auth_clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    clock = {"now": 1_900_000_000.0}
    monkeypatch.setattr(auth_module, "time", SimpleNamespace(time=lambda: clock["now"]))
    return clock


@pytest.mark.asyncio
async def test_private_key_auth_signs_a_five_minute_rs256_token_and_reuses_it() -> None:
    private_key, public_key = _rsa_private_key()
    auth = WorkerAuth.rs256_private_key(_PRIVATE_KEY_APP_TOKEN, private_key)
    await auth.authenticate("https://example.test")

    first = auth.access_token()
    claims = jwt.decode(first, public_key, algorithms=["RS256"])
    assert claims["iss"] == _PRIVATE_KEY_APP_TOKEN
    assert 0 < claims["exp"] - time.time() <= auth_module.PRIVATE_KEY_JWT_LIFETIME_SECONDS
    assert set(claims) == {"iss", "exp"}
    # 签一次后复用，不会每次取用都重签
    assert auth.access_token() == first
    assert private_key not in first
    # 私钥原文不进入任何实例属性（只保留解析后的密钥对象）
    assert private_key.strip() not in repr(vars(auth))


def test_private_key_auth_re_signs_when_less_than_a_minute_remains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _freeze_auth_clock(monkeypatch)
    private_key, public_key = _rsa_private_key()
    auth = WorkerAuth.rs256_private_key(_PRIVATE_KEY_APP_TOKEN, private_key)
    before = auth.access_token()
    # 同一秒内重签得到的是相同的令牌，所以把时钟拨到余量之内再验证重签
    clock["now"] += auth_module.PRIVATE_KEY_JWT_LIFETIME_SECONDS - 1
    assert auth._expires_at - clock["now"] < auth_module.PRIVATE_KEY_JWT_REFRESH_MARGIN_SECONDS

    after = auth.access_token()

    assert after != before
    claims = jwt.decode(after, public_key, algorithms=["RS256"])
    assert claims["exp"] == int(clock["now"]) + auth_module.PRIVATE_KEY_JWT_LIFETIME_SECONDS
    # 余量之内仍然复用
    assert auth.access_token() == after


@pytest.mark.asyncio
async def test_private_key_auth_re_signs_once_and_retries_after_a_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _freeze_auth_clock(monkeypatch)
    private_key, _ = _rsa_private_key()
    auth = WorkerAuth.rs256_private_key(_PRIVATE_KEY_APP_TOKEN, private_key)
    stale = auth.access_token()
    clock["now"] += 1
    release = asyncio.Event()
    rejected: list[str] = []
    accepted: list[str] = []

    async def operation() -> str:
        token = auth.access_token()
        if token == stale:
            rejected.append(token)
            await release.wait()
            raise ApiError(401)
        accepted.append(token)
        return token

    pending = [asyncio.create_task(auth.execute_with_retry(operation)) for _ in range(8)]
    await asyncio.sleep(0)
    release.set()

    assert await asyncio.gather(*pending) == [accepted[0]] * 8
    assert rejected == [stale] * 8
    assert len(set(accepted)) == 1 and accepted[0] != stale
    # 8 个并发请求只触发一次重签
    assert auth.generation == 1


def test_private_key_auth_signs_concurrently_without_losing_the_lock() -> None:
    private_key, public_key = _rsa_private_key()
    auth = WorkerAuth.rs256_private_key(_PRIVATE_KEY_APP_TOKEN, private_key)
    with ThreadPoolExecutor(max_workers=8) as pool:
        tokens = list(pool.map(lambda _: auth.access_token(), range(32)))
    assert len(set(tokens)) == 1
    jwt.decode(tokens[0], public_key, algorithms=["RS256"])


@pytest.mark.parametrize(
    ("form", "encoding", "key_format"),
    [
        pytest.param(
            "pem", serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, id="pkcs8-pem"
        ),
        pytest.param(
            "pem",
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            id="pkcs1-pem",
        ),
        pytest.param(
            "escaped",
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            id="literal-backslash-n",
        ),
        pytest.param(
            "bare",
            serialization.Encoding.DER,
            serialization.PrivateFormat.PKCS8,
            id="bare-pkcs8-der",
        ),
        pytest.param(
            "bare",
            serialization.Encoding.DER,
            serialization.PrivateFormat.TraditionalOpenSSL,
            id="bare-pkcs1-der",
        ),
    ],
)
def test_private_key_auth_accepts_the_java_and_node_key_input_forms(
    form: str, encoding: serialization.Encoding, key_format: serialization.PrivateFormat
) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    material = key.private_bytes(encoding, key_format, serialization.NoEncryption())
    if form == "escaped":
        private_key = material.decode().replace("\n", "\\n")
    else:
        private_key = base64.b64encode(material).decode() if form == "bare" else material.decode()

    auth = WorkerAuth.rs256_private_key(_PRIVATE_KEY_APP_TOKEN, private_key)

    claims = jwt.decode(auth.access_token(), key.public_key(), algorithms=["RS256"])
    assert claims["iss"] == _PRIVATE_KEY_APP_TOKEN


@pytest.mark.parametrize(
    "private_key",
    [
        pytest.param("not a key", id="garbage"),
        pytest.param(
            "-----BEGIN PRIVATE KEY-----\nnot a key\n-----END PRIVATE KEY-----", id="pem-garbage"
        ),
        pytest.param(
            Ed25519PrivateKey.generate()
            .private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            .decode(),
            id="ed25519-pem",
        ),
        pytest.param(
            base64.b64encode(
                Ed25519PrivateKey.generate().private_bytes(
                    serialization.Encoding.DER,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            ).decode(),
            id="ed25519-bare-der",
        ),
    ],
)
def test_private_key_auth_rejects_non_rsa_keys_and_garbage_without_echoing_them(
    private_key: str,
) -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        WorkerAuth.rs256_private_key(_PRIVATE_KEY_APP_TOKEN, private_key)

    message = str(excinfo.value)
    assert message.startswith("Invalid private key for rs256_private_key")
    assert "PRIVATE KEY" not in message
    for line in private_key.replace("\\n", "\n").splitlines():
        body = "".join(line.split())
        if body and not body.startswith("-----"):
            assert body not in message


@pytest.mark.parametrize(
    "private_key",
    [
        pytest.param("", id="blank"),
        pytest.param("not a key", id="garbage"),
        pytest.param(
            Ed25519PrivateKey.generate()
            .private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            .decode(),
            id="ed25519",
        ),
    ],
)
def test_private_key_auth_rejects_unusable_private_keys(private_key: str) -> None:
    with pytest.raises(ConfigurationError, match="Invalid private key for rs256_private_key"):
        WorkerAuth.rs256_private_key(_PRIVATE_KEY_APP_TOKEN, private_key)
    with pytest.raises(ConfigurationError, match="Authentication token is required"):
        WorkerAuth.rs256_private_key("  ", private_key or "unused")


# --- 401 retry through the real RestClient, wired like DigitalWorker --------------


class _StaleTokenGate:
    """401 for the stale token, 200 otherwise; records every Authorization header.

    A frozen clock would make the re-signed token identical to the stale one, so a
    rejection also advances the clock by a second before the client re-signs.
    """

    def __init__(self, stale: str, clock: dict[str, float], *, always: bool = False) -> None:
        self._stale = f"Bearer {stale}"
        self._clock = clock
        self._always = always
        self.tokens: list[str | None] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.tokens.append(request.headers.get("Authorization"))
        if self._always or self.tokens[-1] == self._stale:
            self._clock["now"] += 1
            return httpx.Response(401, json={"detail": "stale token"})
        return httpx.Response(200, json={"ok": True})


def _worker_wired_rest_client(
    worker: DigitalWorker, gate: _StaleTokenGate
) -> tuple[RestClient, httpx.AsyncClient]:
    """The RestClient DigitalWorker builds, with its on_unauthorized wiring, on a local
    transport."""
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(gate))
    rest = RestClient(
        worker.base_url,
        access_token=worker._access_token,
        timeout=worker.request_timeout,
        credential_headers=worker._credential_headers,
        client=http_client,
        on_unauthorized=(
            worker._refresh_after_unauthorized if worker.auth.supports_refresh else None
        ),
        login_path_patterns=worker._login_path_patterns,
    )
    return rest, http_client


def _private_key_worker(tmp_path: Path) -> tuple[DigitalWorker, str]:
    private_key, _ = _rsa_private_key()
    worker = DigitalWorker(
        base_url="https://example.test",
        auth=WorkerAuth.rs256_private_key(_PRIVATE_KEY_APP_TOKEN, private_key),
        workspace=tmp_path,
        identity=WorkerIdentity("worker-1", "Worker"),
        identity_validator=SimpleNamespace(validate=lambda *args: None),
    )
    return worker, worker.auth.access_token()


@pytest.mark.asyncio
async def test_real_rest_client_recovers_from_a_transient_401_with_one_re_sign(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = _freeze_auth_clock(monkeypatch)
    worker, stale = _private_key_worker(tmp_path)
    gate = _StaleTokenGate(stale, clock)
    rest, http_client = _worker_wired_rest_client(worker, gate)
    try:
        result = await worker.auth.execute_with_retry(lambda: rest.get("/api/v1/thing"))

        assert result == {"ok": True}
        assert gate.tokens == [f"Bearer {stale}", f"Bearer {worker.auth.access_token()}"]
        assert worker.auth.access_token() != stale
        assert worker.auth.generation == 1
    finally:
        await rest.aclose()
        await http_client.aclose()
        await worker.aclose()


@pytest.mark.asyncio
async def test_real_rest_client_bounds_the_requests_for_a_permanently_rejected_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = _freeze_auth_clock(monkeypatch)
    worker, stale = _private_key_worker(tmp_path)
    # RestClient 重试一次，execute_with_retry 再重试一次：共 4 个请求、2 次重签
    gate = _StaleTokenGate(stale, clock, always=True)
    rest, http_client = _worker_wired_rest_client(worker, gate)
    try:
        with pytest.raises(ApiError) as excinfo:
            await worker.auth.execute_with_retry(lambda: rest.get("/api/v1/thing"))

        assert excinfo.value.status_code == 401
        assert len(gate.tokens) == 4
        assert worker.auth.generation == 2
    finally:
        await rest.aclose()
        await http_client.aclose()
        await worker.aclose()


@pytest.mark.asyncio
async def test_concurrent_401s_through_the_real_rest_client_re_sign_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = _freeze_auth_clock(monkeypatch)
    worker, stale = _private_key_worker(tmp_path)
    gate = _StaleTokenGate(stale, clock)
    rest, http_client = _worker_wired_rest_client(worker, gate)
    try:
        results = await asyncio.gather(
            *(worker.auth.execute_with_retry(lambda: rest.get("/api/v1/thing")) for _ in range(8))
        )

        assert results == [{"ok": True}] * 8
        assert f"Bearer {stale}" in gate.tokens
        assert gate.tokens[-1] != f"Bearer {stale}"
        assert worker.auth.generation == 1
        assert len(gate.tokens) <= 16
    finally:
        await rest.aclose()
        await http_client.aclose()
        await worker.aclose()
