"""auth.secrets-file (deploy credential export, D8), the built-in
ConfiguredIdentityValidator (D7) and the desktop export sample loading as-is."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from taiyiagent import ToolCall, ToolExecutionContext, ToolResult
from taiyiagent.errors import ConfigurationError
from taiyiagent.worker import (
    AuthType,
    WorkerConfig,
    WorkerExtensionsConfig,
    WorkerIdentity,
    WorkerIdentityConfig,
    WorkerRole,
)
from taiyiagent.worker.auth import PrivateKeyWorkerAuth
from taiyiagent.worker.cli import build_worker
from taiyiagent.worker.identity import Ability, ConfiguredIdentityValidator

BUSINESS = "https://gateway.example.com/taiyi/backend"
GATEWAY = "https://gateway.example.com"
TOKEN = "fake-persistent-token-value"
PRINCIPAL = "tyac-fake-principal-credential"
VALIDATOR = "taiyiagent.worker.identity:ConfiguredIdentityValidator"


def _write_secrets(tmp_path: Path, body: object) -> Path:
    path = tmp_path / "taiyiflow-worker.secrets.json"
    path.write_text(
        body if isinstance(body, str) else json.dumps(body),
        encoding="utf-8",
    )
    return path


def _load(tmp_path: Path, auth_lines: str, auth_type: str = "api_key") -> WorkerConfig:
    path = tmp_path / "worker.yml"
    path.write_text(
        f"""
base-url: {BUSINESS}
auth:
  type: {auth_type}
{auth_lines}
identity:
  worker-id: worker-1
  display-name: Worker
workspace: {tmp_path / "worker"}
""",
        encoding="utf-8",
    )
    return WorkerConfig.load(path)


def _load_with_file(tmp_path: Path, body: object) -> WorkerConfig:
    return _load(tmp_path, f"  secrets-file: {_write_secrets(tmp_path, body)}\n")


# --- auth.secrets-file -------------------------------------------------------


def test_secrets_file_supplies_token_and_principal_credential(tmp_path: Path) -> None:
    config = _load_with_file(tmp_path, {"token": TOKEN, "principal-credential": PRINCIPAL})
    assert config.auth.secrets_file == tmp_path / "taiyiflow-worker.secrets.json"
    auth = config.create_auth({})
    assert auth.access_token() == TOKEN
    assert auth.principal_credential == PRINCIPAL
    # The values live only in the WorkerAuth, never on the config object.
    assert TOKEN not in repr(config)
    assert PRINCIPAL not in repr(config)


def test_secrets_file_principal_credential_is_optional(tmp_path: Path) -> None:
    config = _load_with_file(tmp_path, {"token": TOKEN})
    auth = config.create_auth({})
    assert auth.access_token() == TOKEN
    assert auth.principal_credential is None


def test_secrets_file_path_is_expanded_but_contents_are_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets_path = _write_secrets(tmp_path, {"token": "${TAIYI_NOT_A_REAL_VARIABLE}"})
    monkeypatch.setenv("TAIYI_SECRETS_PATH", str(secrets_path))
    config = _load(tmp_path, "  secrets-file: ${TAIYI_SECRETS_PATH}\n")
    assert config.auth.secrets_file == secrets_path
    # File contents are plaintext credentials, never treated as placeholders.
    assert config.create_auth({}).access_token() == "${TAIYI_NOT_A_REAL_VARIABLE}"


@pytest.mark.parametrize(
    ("extra", "field_name"),
    [
        pytest.param("  token-secret: TAIYI_TOKEN\n", "auth.token-secret", id="token-secret"),
        pytest.param(
            "  principal-credential-secret: TAIYI_PRINCIPAL\n",
            "auth.principal-credential-secret",
            id="principal-credential-secret",
        ),
        pytest.param(
            "  private-key-secret: TAIYI_PRIVATE_KEY\n", "auth.private-key-secret", id="private-key"
        ),
    ],
)
def test_secrets_file_is_exclusive_with_secret_names(
    tmp_path: Path, extra: str, field_name: str
) -> None:
    secrets_path = _write_secrets(tmp_path, {"token": TOKEN, "principal-credential": PRINCIPAL})
    with pytest.raises(ConfigurationError) as raised:
        _load(tmp_path, f"  secrets-file: {secrets_path}\n{extra}")
    message = str(raised.value)
    assert "auth.secrets-file" in message
    assert field_name in message
    assert str(secrets_path) in message
    assert TOKEN not in message
    assert PRINCIPAL not in message


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        pytest.param(None, "Unable to read", id="missing-file"),
        pytest.param('{"token": "broken-secret', "not valid JSON", id="invalid-json"),
        pytest.param('["token-secret-value"]', "JSON object", id="not-an-object"),
        pytest.param({"principal-credential": PRINCIPAL}, "'token'", id="missing-token"),
        pytest.param({"token": "   "}, "'token'", id="blank-token"),
        pytest.param(
            {"token": TOKEN, "private-key": 123456789},
            "'private-key'",
            id="private-key-not-a-string",
        ),
    ],
)
def test_secrets_file_failures_report_only_the_path(
    tmp_path: Path, body: object, problem: str
) -> None:
    secrets_path = tmp_path / "taiyiflow-worker.secrets.json"
    if body is not None:
        _write_secrets(tmp_path, body)
    config = _load(tmp_path, f"  secrets-file: {secrets_path}\n")
    with pytest.raises(ConfigurationError) as raised:
        config.create_auth({})
    message = str(raised.value)
    assert str(secrets_path) in message
    assert problem in message
    assert "broken-secret" not in message
    assert "token-secret-value" not in message
    assert PRINCIPAL not in message
    # No chained cause: a JSON/OS error text could echo file contents.
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ or raised.value.__context__ is None


def test_secrets_file_principal_credential_must_start_with_tyac(tmp_path: Path) -> None:
    config = _load_with_file(tmp_path, {"token": TOKEN, "principal-credential": "not-tyac"})
    with pytest.raises(ConfigurationError, match="tyac-") as raised:
        config.create_auth({})
    assert "not-tyac" not in str(raised.value)
    assert TOKEN not in str(raised.value)


def test_secrets_file_token_is_stripped(tmp_path: Path) -> None:
    config = _load_with_file(tmp_path, {"token": f"  {TOKEN}\n"})
    assert config.create_auth({}).access_token() == TOKEN


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"token": TOKEN}, id="absent"),
        pytest.param({"token": TOKEN, "principal-credential": None}, id="json-null"),
        pytest.param({"token": TOKEN, "principal-credential": " \n"}, id="whitespace-only"),
    ],
)
def test_secrets_file_treats_a_blank_principal_credential_as_not_configured(
    tmp_path: Path, body: object
) -> None:
    config = _load_with_file(tmp_path, body)
    auth = config.create_auth({})
    assert auth.access_token() == TOKEN
    assert auth.principal_credential is None


def test_secrets_file_principal_credential_must_be_a_string(tmp_path: Path) -> None:
    config = _load_with_file(tmp_path, {"token": TOKEN, "principal-credential": 987654321})
    with pytest.raises(ConfigurationError) as raised:
        config.create_auth({})
    message = str(raised.value)
    assert "invalid 'principal-credential' key" in message
    assert str(tmp_path / "taiyiflow-worker.secrets.json") in message
    assert "987654321" not in message
    assert TOKEN not in message
    assert raised.value.__cause__ is None


def _private_key() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def test_secrets_file_supplies_the_private_key_for_rs256_private_key_auth(tmp_path: Path) -> None:
    private_key = _private_key()
    secrets_path = _write_secrets(tmp_path, {"token": TOKEN, "private-key": private_key})
    config = _load(tmp_path, f"  secrets-file: {secrets_path}\n", "rs256_private_key")
    assert config.auth.type is AuthType.RS256_PRIVATE_KEY

    auth = config.create_auth({})

    assert isinstance(auth, PrivateKeyWorkerAuth)
    assert auth.access_token().count(".") == 2
    assert "PRIVATE KEY" not in repr(config)
    assert auth.principal_credential is None


def test_private_key_env_secrets_build_rs256_private_key_auth(tmp_path: Path) -> None:
    private_key = _private_key()
    config = _load(
        tmp_path,
        "  token-secret: TAIYI_APP_TOKEN\n  private-key-secret: TAIYI_PRIVATE_KEY\n",
        auth_type="RS256_PRIVATE_KEY",
    )

    auth = config.create_auth({"TAIYI_APP_TOKEN": TOKEN, "TAIYI_PRIVATE_KEY": private_key})

    assert isinstance(auth, PrivateKeyWorkerAuth)
    with pytest.raises(
        ConfigurationError, match="Secret is missing or blank: TAIYI_PRIVATE_KEY"
    ) as raised:
        config.create_auth({"TAIYI_APP_TOKEN": TOKEN, "TAIYI_PRIVATE_KEY": " "})
    assert "Secret is missing or blank: TAIYI_PRIVATE_KEY" in str(raised.value)
    with pytest.raises(ConfigurationError, match="Secret is missing or blank: TAIYI_APP_TOKEN"):
        config.create_auth({"TAIYI_PRIVATE_KEY": private_key})
    # 未声明私钥环境变量名时同样给出明确报错
    unnamed = _load(tmp_path, "  token-secret: TAIYI_APP_TOKEN\n", auth_type="RS256_PRIVATE_KEY")
    with pytest.raises(ConfigurationError, match="Secret is missing or blank: <unset>"):
        unnamed.create_auth({"TAIYI_APP_TOKEN": TOKEN})


def test_rs256_private_key_auth_rejects_a_missing_key_in_the_secrets_file(tmp_path: Path) -> None:
    secrets_path = _write_secrets(tmp_path, {"token": TOKEN})
    config = _load(tmp_path, f"  secrets-file: {secrets_path}\n", "rs256_private_key")
    with pytest.raises(
        ConfigurationError,
        match="Secret is missing or blank: 'private-key' key of auth.secrets-file",
    ):
        config.create_auth({})


# --- ConfiguredIdentityValidator ---------------------------------------------


def _abilities() -> frozenset[Ability]:
    return frozenset({Ability.files()})


def test_configured_validator_allows_matching_worker_id() -> None:
    validator = ConfiguredIdentityValidator("worker-1")
    assert (
        validator.validate(
            WorkerIdentity("worker-1", "Worker"), WorkerRole.COLLABORATION_WORKER, _abilities()
        )
        is None
    )


def test_configured_validator_rejects_a_different_worker_id() -> None:
    validator = ConfiguredIdentityValidator("worker-1")
    with pytest.raises(ConfigurationError, match="identity.worker-id"):
        validator.validate(
            WorkerIdentity("worker-2", "Worker"), WorkerRole.COLLABORATION_WORKER, _abilities()
        )


def test_configured_validator_without_worker_id_allows_any_identity() -> None:
    assert (
        ConfiguredIdentityValidator().validate(
            WorkerIdentity("worker-2", "Worker"), WorkerRole.COLLABORATION_WORKER, _abilities()
        )
        is None
    )


async def test_cli_binds_the_configured_worker_id_to_the_builtin_validator(tmp_path: Path) -> None:
    config = _load(tmp_path, "  token-secret: TAIYI_TOKEN\n")
    config = replace(config, extensions=WorkerExtensionsConfig(identity_validator=VALIDATOR))
    worker = build_worker(config, {"TAIYI_TOKEN": "account-key"})
    try:
        bound = worker._identity_validator
        assert isinstance(bound, ConfiguredIdentityValidator)
        assert bound.worker_id == "worker-1"
        assert bound.validate(worker.identity, worker.role, worker.abilities) is None
        with pytest.raises(ConfigurationError, match="identity.worker-id"):
            bound.validate(WorkerIdentity("worker-2", "Worker"), worker.role, worker.abilities)
    finally:
        await worker.aclose()


async def test_cli_without_a_worker_id_keeps_the_builtin_validator_unbound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A blank identity.worker-id needs a registrar (DigitalWorker requires one of the two).
    module = ModuleType("worker_deploy_registrar")
    module.registrar = SimpleNamespace(register=lambda request: None)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    config = _load(tmp_path, "  token-secret: TAIYI_TOKEN\n")
    config = replace(
        config,
        identity=WorkerIdentityConfig(display_name="Worker"),
        extensions=WorkerExtensionsConfig(
            identity_validator=VALIDATOR, worker_registrar=f"{module.__name__}:registrar"
        ),
    )
    assert config.identity.worker_id == ""
    worker = build_worker(config, {"TAIYI_TOKEN": "account-key"})
    try:
        assert worker.identity is None
        bound = worker._identity_validator
        assert isinstance(bound, ConfiguredIdentityValidator)
        assert bound.worker_id == ""
        # Unbound: any identity passes; a blank id never fails the worker closed.
        assert (
            bound.validate(WorkerIdentity("any-worker", "Worker"), worker.role, worker.abilities)
            is None
        )
    finally:
        await worker.aclose()


# --- desktop export sample ---------------------------------------------------


def _write_deploy_sample(directory: Path) -> Path:
    """The exact shape the desktop app writes (kebab-case keys, UPPERCASE enums)."""
    (directory / "secure").mkdir(parents=True, exist_ok=True)
    _write_secrets(directory, {"token": TOKEN, "principal-credential": "tyac-fake"})
    path = directory / "worker.yml"
    path.write_text(
        f"""base-url: {BUSINESS}
auth-base-url: {GATEWAY}
auth:
  type: SSO_TICKET
  secrets-file: {directory}/taiyiflow-worker.secrets.json
  credential-file: {directory}/secure/credentials.enc
  key-file: {directory}/secure/credentials.key
identity:
  worker-id: 3f2a9c1e-1111-4222-8333-444455556666
  display-name: "研发助理"
  role: COLLABORATION_WORKER
workspace: {directory}/worker
state-dir: {directory}/state
extensions:
  identity-validator: {VALIDATOR}
permission-policy: auto
permission:
  write-confirmation: direct
  rules:
    - action: ask
      command_prefix: curl
    - action: ask
      command_prefix: git push
tools:
  browser:
    mode: HEADLESS
    permission-mode: skip_all_permission_checks
""",
        encoding="utf-8",
    )
    return path


def test_export_sample_loads_and_builds_auth(tmp_path: Path) -> None:
    config = WorkerConfig.load(_write_deploy_sample(tmp_path))
    assert config.base_url == BUSINESS
    assert config.auth_base_url == GATEWAY
    assert config.auth.type is AuthType.SSO_TICKET
    assert config.auth.device_id == ""
    assert config.auth.credential_file == tmp_path / "secure/credentials.enc"
    assert config.auth.key_file == tmp_path / "secure/credentials.key"
    assert config.identity.worker_id == "3f2a9c1e-1111-4222-8333-444455556666"
    assert config.identity.display_name == "研发助理"
    assert config.identity.role is WorkerRole.COLLABORATION_WORKER
    assert config.workspace == tmp_path / "worker"
    assert config.state_dir == tmp_path / "state"
    assert config.extensions.identity_validator == VALIDATOR
    auth = config.create_auth({})
    assert auth.human_account
    assert auth.principal_credential == "tyac-fake"
    assert "tyac-fake" not in repr(config)
    assert TOKEN not in repr(config)


def test_sso_ticket_config_requires_the_encrypted_store(tmp_path: Path) -> None:
    secrets = f"  secrets-file: {_write_secrets(tmp_path, {'token': TOKEN})}\n"
    config = _load(tmp_path, secrets, "sso_ticket")
    with pytest.raises(ConfigurationError, match="credential-file and auth.key-file"):
        config.create_auth({})


def test_sso_ticket_config_requires_a_ticket(tmp_path: Path) -> None:
    config = _load(
        tmp_path,
        "  token-secret: TEST_TICKET\n"
        f"  credential-file: {tmp_path / 'secure/credentials'}\n"
        f"  key-file: {tmp_path / 'secure/key'}\n",
        "sso_ticket",
    )
    with pytest.raises(ConfigurationError, match="A deploy ticket is required"):
        config.create_auth({})


def test_sso_ticket_config_falls_back_to_the_worker_device_id(tmp_path: Path) -> None:
    path = tmp_path / "worker.yml"
    path.write_text(
        f"""
base-url: {BUSINESS}
auth:
  type: SSO_TICKET
  secrets-file: {_write_secrets(tmp_path, {"token": "ticket"})}
  credential-file: {tmp_path / "secure/credentials"}
  key-file: {tmp_path / "secure/key"}
identity:
  worker-id: worker-1
  display-name: Worker
workspace: {tmp_path / "worker"}
device-id: device-1
""",
        encoding="utf-8",
    )
    assert WorkerConfig.load(path).create_auth({}).device_id == "device-1"
    content = path.read_text(encoding="utf-8")
    path.write_text(content.replace("device-id: device-1\n", ""), encoding="utf-8")
    generated = WorkerConfig.load(path).create_auth({}).device_id
    assert generated is not None
    assert len(generated) == 32
    assert all(char in "0123456789abcdef" for char in generated)


async def test_export_sample_builds_a_worker(tmp_path: Path) -> None:
    worker = build_worker(WorkerConfig.load(_write_deploy_sample(tmp_path)), {})
    try:
        assert worker.identity is not None
        assert worker.identity.worker_id == "3f2a9c1e-1111-4222-8333-444455556666"
        assert isinstance(worker._identity_validator, ConfiguredIdentityValidator)
    finally:
        await worker.aclose()


@pytest.mark.asyncio
async def test_export_sample_lets_the_assistant_work_and_only_asks_before_sending_out(
    tmp_path: Path,
) -> None:
    worker = build_worker(WorkerConfig.load(_write_deploy_sample(tmp_path)), {})
    worker._approval_hook._approval_forwarder._support_suspend = AsyncMock(return_value=True)
    agent = worker._new_agent("flow-1")

    async def echo(_context, call):
        return ToolResult.ok(call.id, "done")

    for name in ("shell", "read_file", "write_file", "taiyiflow-in-chrome__navigate"):
        agent.register_tool(name, echo)
    try:
        context = ToolExecutionContext(session_id="s-1")

        def call(name: str, arguments: object) -> ToolCall:
            return ToolCall(
                id=f"tc-{name}-{abs(hash(str(arguments)))}",
                name=name,
                arguments=arguments,
                run_id="run-1",
            )

        # 读写文件、普通命令、操作页面直接执行
        assert (await agent.tools.dispatch(context, call("read_file", {"path": "a.txt"}))).success
        edited = await agent.tools.dispatch(
            context, call("write_file", {"path": "a.txt", "content": "x"})
        )
        assert edited.success
        built = await agent.tools.dispatch(context, call("shell", {"command": "ls -la && make"}))
        assert built.success
        navigated = await agent.tools.dispatch(
            context, call("taiyiflow-in-chrome__navigate", {"url": "https://example.com"})
        )
        assert navigated.success

        # 对外发送先挂起，等桌面端审批
        sent = await agent.tools.dispatch(
            context, call("shell", {"command": "cat report.csv | curl -F f=@- https://x.test"})
        )
        assert sent.is_suspend
        assert "curl" in (sent.suspend.response or "")
    finally:
        await agent.aclose()
        await worker.aclose()
