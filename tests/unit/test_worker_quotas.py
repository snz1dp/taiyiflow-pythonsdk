from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from taiyiagent import TaiyiAgent
from taiyiagent.errors import ConfigurationError, LicenseExpiredError
from taiyiagent.models import StreamProtocol
from taiyiagent.plugins import PluginManager, ShellPlugin, register_builtin_plugins
from taiyiagent.worker import DigitalWorker, WorkerAuth, WorkerIdentity
from taiyiagent.worker.cli import build_worker
from taiyiagent.worker.config import WorkerConfig, WorkerShellConfig, WorkerSubtaskConfig

BASE = "https://taiyi.test"

YAML_BASE = """
base-url: https://taiyi.test
auth:
  type: api_key
  token-secret: TEST_TOKEN
identity:
  worker-id: worker-1
  display-name: Worker
workspace: {workspace}
extensions:
  identity-validator: worker_quota_test_extensions:validator
"""


@pytest.fixture(autouse=True)
def _extension_module() -> object:
    module = ModuleType("worker_quota_test_extensions")
    module.validator = SimpleNamespace(validate=lambda *args: None)
    sys.modules[module.__name__] = module
    yield
    sys.modules.pop(module.__name__, None)


def load_yaml(tmp_path: Path, tools_yaml: str = "") -> WorkerConfig:
    content = YAML_BASE.format(workspace=tmp_path / "workspace") + tools_yaml
    config_path = tmp_path / "worker.yml"
    config_path.write_text(content, encoding="utf-8")
    return WorkerConfig.load(config_path)


def make_worker(tmp_path: Path, **kwargs: Any) -> DigitalWorker:
    return DigitalWorker(
        base_url=BASE,
        auth=WorkerAuth.api_key("secret"),
        workspace=tmp_path / "workspace",
        identity=WorkerIdentity("worker-1", "Worker"),
        identity_validator=SimpleNamespace(validate=lambda *args: None),
        **kwargs,
    )


def test_shell_register_accepts_timeout(tmp_path: Path) -> None:
    manager = PluginManager()
    plugin = ShellPlugin.register(manager, tmp_path, [], timeout=12.0)
    assert plugin.timeout == 12.0


def test_builtin_registration_threads_shell_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def recorder(manager: PluginManager, root: Path, commands: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(ShellPlugin, "register", staticmethod(recorder))
    register_builtin_plugins(PluginManager(), tmp_path, shell_command_timeout=9.0)
    assert captured["timeout"] == 9.0


def test_agent_rejects_non_positive_shell_timeout(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="shell_command_timeout must be positive"):
        TaiyiAgent(
            base_url=BASE,
            flow_id="flow-id",
            api_key="secret",
            stream_protocol=StreamProtocol.SSE,
            identity_path=tmp_path / "client-id",
            shell_command_timeout=0,
        )


def test_worker_rejects_invalid_limits(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="shell_command_timeout must be positive"):
        make_worker(tmp_path, shell_command_timeout=0)
    with pytest.raises(ConfigurationError, match="Subtask limits must be positive"):
        make_worker(tmp_path, subtask_max_tasks=0)
    with pytest.raises(ConfigurationError, match="Subtask limits must be positive"):
        make_worker(tmp_path, subtask_timeout=-1)


def test_shell_config_validation() -> None:
    assert WorkerShellConfig().command_timeout == 30.0
    with pytest.raises(ConfigurationError, match="tools.shell.command-timeout must be positive"):
        WorkerShellConfig(command_timeout=0)


def test_subtask_config_validation() -> None:
    config = WorkerSubtaskConfig()
    assert (config.max_tasks, config.max_parallelism, config.timeout) == (16, 4, 3600.0)
    with pytest.raises(ConfigurationError, match="tools.subtask limits must be positive"):
        WorkerSubtaskConfig(max_parallelism=0)


def test_yaml_shell_and_subtask_defaults(tmp_path: Path) -> None:
    config = load_yaml(tmp_path)
    assert config.tools.shell.command_timeout == 30.0
    assert config.tools.subtask.max_tasks == 16
    assert config.tools.subtask.max_parallelism == 4
    assert config.tools.subtask.timeout == 3600.0


def test_yaml_shell_and_subtask_values(tmp_path: Path) -> None:
    config = load_yaml(
        tmp_path,
        "tools:\n"
        "  shell:\n"
        "    command-timeout: PT45S\n"
        "  subtask:\n"
        "    max-tasks: 8\n"
        "    max-parallelism: 2\n"
        "    timeout: 600\n",
    )
    assert config.tools.shell.command_timeout == 45.0
    assert config.tools.subtask.max_tasks == 8
    assert config.tools.subtask.max_parallelism == 2
    assert config.tools.subtask.timeout == 600.0


@pytest.mark.parametrize(
    ("fragment", "message"),
    [
        ("tools:\n  shell:\n    command-timeout: 0\n", "tools.shell.command-timeout"),
        ("tools:\n  shell:\n    command-timeout: PT0S\n", "tools.shell.command-timeout"),
        ("tools:\n  subtask:\n    max-tasks: 0\n", "tools.subtask"),
        ("tools:\n  subtask:\n    timeout: -5\n", "tools.subtask"),
    ],
)
def test_yaml_invalid_limits_fail_fast(tmp_path: Path, fragment: str, message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        load_yaml(tmp_path, fragment)


def test_new_agent_keeps_local_subtask_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def recorder(*args: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("taiyiagent.worker.worker.SubtaskOrchestrator", recorder)
    worker = make_worker(tmp_path, subtask_max_parallelism=6, subtask_max_tasks=20)
    worker._new_agent("flow-a")
    assert captured["max_parallelism"] == 6
    assert captured["max_tasks"] == 20
    assert captured["timeout"] == 3600.0


def test_new_agent_merges_server_subtask_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def recorder(*args: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("taiyiagent.worker.worker.SubtaskOrchestrator", recorder)
    worker = make_worker(tmp_path, subtask_max_parallelism=10)
    worker._subtask_server_parallelism = 3
    worker._new_agent("flow-a")
    assert captured["max_parallelism"] == 3


def test_server_zero_disables_run_subtask(tmp_path: Path) -> None:
    worker = make_worker(tmp_path)
    worker._subtask_server_parallelism = 0
    agent = worker._new_agent("flow-a")
    assert "run_subtask" not in {definition.name for definition in agent.plugins.definitions}


@respx.mock
async def test_load_subtask_quota_success(tmp_path: Path) -> None:
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"max_parallelism_subtask": 5})
    )
    worker = make_worker(tmp_path)
    await worker._load_subtask_quota()
    assert worker._subtask_server_parallelism == 5
    await worker.aclose()


@respx.mock
async def test_load_subtask_quota_failure_keeps_local(tmp_path: Path) -> None:
    respx.get(BASE + "/api/v1/config").mock(return_value=httpx.Response(500))
    worker = make_worker(tmp_path)
    await worker._load_subtask_quota()
    assert worker._subtask_server_parallelism is None
    await worker.aclose()


class _RecordingHook:
    def __init__(self) -> None:
        self.errors: list[tuple[str, BaseException]] = []

    async def on_error(self, stage: str, error: BaseException) -> None:
        self.errors.append((stage, error))


@respx.mock
async def test_expired_license_warns_without_blocking(tmp_path: Path) -> None:
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(
            200, json={"max_parallelism_subtask": 5, "license": {"expired": True}}
        )
    )
    hook = _RecordingHook()
    worker = make_worker(tmp_path, worker_hooks=[hook])
    await worker._load_subtask_quota()
    assert worker._subtask_server_parallelism == 5
    assert len(hook.errors) == 1
    stage, error = hook.errors[0]
    assert stage == "license"
    assert isinstance(error, LicenseExpiredError)
    assert error.code == "license_expired"
    await worker.aclose()


@respx.mock
async def test_active_or_absent_license_does_not_warn(tmp_path: Path) -> None:
    for license_payload in (None, {"expired": False}, {}):
        payload: dict[str, Any] = {"max_parallelism_subtask": 5}
        if license_payload is not None:
            payload["license"] = license_payload
        respx.get(BASE + "/api/v1/config").mock(return_value=httpx.Response(200, json=payload))
        hook = _RecordingHook()
        worker = make_worker(tmp_path, worker_hooks=[hook])
        await worker._load_subtask_quota()
        assert hook.errors == []
        await worker.aclose()


def test_yaml_shell_timeout_reaches_shell_plugin(tmp_path: Path) -> None:
    config = load_yaml(
        tmp_path,
        "tools:\n"
        "  builtin-tools: true\n"
        "  shell:\n"
        "    command-timeout: PT45S\n"
        "  subtask:\n"
        "    max-tasks: 8\n"
        "    max-parallelism: 2\n"
        "    timeout: 600\n",
    )
    worker = build_worker(config, {"TEST_TOKEN": "secret"})
    assert worker.shell_command_timeout == 45.0
    assert worker.subtask_max_tasks == 8
    assert worker.subtask_max_parallelism == 2
    assert worker.subtask_timeout == 600.0
    agent = worker._new_agent("flow-a")
    handler = agent.plugins._handlers["shell"]
    assert handler.__self__.timeout == 45.0
