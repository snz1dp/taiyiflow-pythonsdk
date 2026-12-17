from __future__ import annotations

import asyncio
import json
import logging
import signal
import socket
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace

import httpx
import pytest

from taiyiagent.browser import BrowserMode
from taiyiagent.collaboration import CollaborationPlugin
from taiyiagent.errors import ConfigurationError
from taiyiagent.transport import JsonObject
from taiyiagent.worker.cli import build_worker, configure_logging, main, run_worker
from taiyiagent.worker.config import (
    AuthType,
    WorkerAuthConfig,
    WorkerBrowserConfig,
    WorkerConfig,
    WorkerExtensionsConfig,
    WorkerHealthCheckConfig,
    WorkerIdentityConfig,
    WorkerSkillsConfig,
    WorkerToolsConfig,
)
from taiyiagent.worker.health import HealthServer


def config(workspace: Path) -> WorkerConfig:
    return WorkerConfig(
        base_url="https://taiyi.test",
        auth=WorkerAuthConfig(type=AuthType.API_KEY, token_secret="TEST_TOKEN"),
        identity=WorkerIdentityConfig(worker_id="worker-1", display_name="Worker"),
        workspace=workspace,
    )


async def test_build_worker_loads_extension_without_exposing_secret(tmp_path: Path) -> None:
    module = ModuleType("worker_test_extensions")
    module.validator = SimpleNamespace(validate=lambda *args: None)
    config_value = replace(
        config(tmp_path),
        extensions=WorkerExtensionsConfig(identity_validator="worker_test_extensions:validator"),
    )
    sys.modules[module.__name__] = module
    try:
        worker = build_worker(config_value, {"TEST_TOKEN": "secret-token"})
        assert worker.identity is not None
        assert worker.identity.worker_id == "worker-1"
        assert "secret-token" not in repr(config_value)
        agent = worker._new_agent("flow-a")
        assert "read_file" not in agent.plugins.tool_names
        assert "image_understanding" not in agent.plugins.tool_names
        # Server-side skills and platform MCP assemble by default (no skills/mcp section).
        assert "skill_list" in agent.plugins.tool_names
        assert "deliver_file" in agent.plugins.tool_names
        assert agent.platform_mcp is not None
        assert agent.browser_runtime is None
        await agent.aclose()
        await worker.aclose()
    finally:
        sys.modules.pop(module.__name__, None)


def test_cli_requires_identity_validator(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="identity-validator"):
        build_worker(config(tmp_path), {"TEST_TOKEN": "secret-token"})


async def test_worker_tool_config_is_explicit_and_uses_agent_skill_client(tmp_path: Path) -> None:
    module = ModuleType("worker_test_tool_extensions")
    module.validator = SimpleNamespace(validate=lambda *args: None)
    sys.modules[module.__name__] = module
    config_value = replace(
        config(tmp_path),
        extensions=WorkerExtensionsConfig(
            identity_validator="worker_test_tool_extensions:validator"
        ),
        tools=WorkerToolsConfig(
            media=True,
            skills=WorkerSkillsConfig(enabled=True, platform_enabled=True, default_names=("demo",)),
            browser=WorkerBrowserConfig(
                mode=BrowserMode.REMOTE_CDP,
                remote_endpoint_secret="CDP_ENDPOINT",
                remote_authorization_secret="CDP_AUTHORIZATION",
            ),
        ),
    )
    try:
        worker = build_worker(
            config_value,
            {
                "TEST_TOKEN": "secret-token",
                "CDP_ENDPOINT": "wss://browser.example/cdp?token=private",
                "CDP_AUTHORIZATION": "Bearer private",
            },
        )
        agent = worker._new_agent("flow-a")
        try:
            assert "image_understanding" in agent.plugins.tool_names
            assert "read_file" not in agent.plugins.tool_names
            assert "skill_list" in agent.plugins.tool_names
            assert "taiyiflow-in-chrome__tabs_create" in agent.plugins.tool_names
            assert agent.skill_supplier is not None
            assert agent.default_skill_names == ("demo",)
            assert agent.browser_runtime is not None
            assert "private" not in repr(agent.browser_runtime.settings)
            assert (
                agent.browser_runtime.settings.remote_headers["Authorization"] == "Bearer private"
            )
        finally:
            await agent.aclose()
        await worker.aclose()
    finally:
        sys.modules.pop(module.__name__, None)


def test_cli_help_does_not_start_worker(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        main(["--help"])
    assert exited.value.code == 0
    assert "--config" in capsys.readouterr().out


@pytest.fixture
def restore_logging() -> Iterator[None]:
    logger = logging.getLogger("taiyiagent")
    saved = (logger.level, logger.propagate, logger.handlers[:])
    yield
    logger.handlers[:] = saved[2]
    logger.setLevel(saved[0])
    logger.propagate = saved[1]


def _health_server(calls: list[int]) -> HealthServer:
    def status() -> JsonObject:
        calls.append(1)
        return {"status": "ok", "connected": True, "active_tasks": 0}

    return HealthServer(status)


async def test_health_server_answers_only_get_health() -> None:
    calls: list[int] = []
    server = _health_server(calls)
    assert server.port is None
    await server.start()
    try:
        assert server.port
        url = f"http://127.0.0.1:{server.port}"
        async with httpx.AsyncClient() as client:
            response = await client.get(f"{url}/health")
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("application/json")
            assert response.headers["cache-control"] == "no-store"
            assert response.json() == {"status": "ok", "connected": True, "active_tasks": 0}
            assert (await client.get(f"{url}/health/")).status_code == 200
            assert (await client.get(f"{url}/metrics")).status_code == 404
            assert (await client.post(f"{url}/health")).status_code == 404
    finally:
        await server.aclose()
    assert server.port is None
    assert len(calls) == 2


async def test_health_server_drops_oversized_request_headers() -> None:
    server = _health_server([])
    await server.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(b"GET /health HTTP/1.1\r\nX-Padding: " + b"a" * 20000 + b"\r\n\r\n")
        await writer.drain()
        assert await asyncio.wait_for(reader.read(), 5) == b""
        writer.close()
    finally:
        await server.aclose()


async def test_worker_health_status_tracks_connection_and_shutdown(tmp_path: Path) -> None:
    module = ModuleType("worker_test_health")
    module.validator = SimpleNamespace(validate=lambda *args: None)
    sys.modules[module.__name__] = module
    try:
        worker = build_worker(
            replace(
                config(tmp_path),
                extensions=WorkerExtensionsConfig(
                    identity_validator="worker_test_health:validator"
                ),
                state_dir=tmp_path / "state",
            ),
            {"TEST_TOKEN": "secret-token"},
        )
        before = worker.health_status()
        assert before == {
            "status": "degraded",
            "state": "offline",
            "connected": False,
            "active_tasks": 0,
            "outbox_pending": 0,
            "last_heartbeat_at": None,
        }
        await worker.aclose()
        assert worker.health_status()["status"] == "stopping"
        assert "secret-token" not in json.dumps(worker.health_status())
    finally:
        sys.modules.pop(module.__name__, None)


async def test_collaboration_reports_last_inbound_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = CollaborationPlugin("https://taiyi.test", api_key="key", client_id="client-1")
    loops: list[str] = []

    async def idle(name: str) -> None:
        loops.append(name)
        await asyncio.Event().wait()

    monkeypatch.setattr(plugin, "_run", lambda: idle("run"))
    monkeypatch.setattr(plugin, "_heartbeat_loop", lambda: idle("heartbeat"))
    await plugin.start()
    await asyncio.sleep(0)
    try:
        assert loops == ["run", "heartbeat"]
        assert plugin.last_heartbeat_at is None
        plugin._touch_inbound()
        assert plugin.last_heartbeat_at is not None
        assert plugin.last_heartbeat_at.endswith("+00:00")
        assert "key" not in plugin.last_heartbeat_at
    finally:
        await plugin.aclose()


def test_health_check_config_defaults_to_disabled_loopback(tmp_path: Path) -> None:
    assert WorkerHealthCheckConfig() == WorkerHealthCheckConfig(port=0, host="127.0.0.1")
    path = tmp_path / "worker.yml"
    path.write_text(
        "base-url: https://taiyi.test\n"
        "workspace: .\n"
        "auth:\n"
        "  type: api_key\n"
        "  token-secret: TEST_TOKEN\n"
        "health_check:\n"
        "  port: 8081\n",
        encoding="utf-8",
    )
    assert WorkerConfig.load(path).health_check == WorkerHealthCheckConfig(port=8081)
    with pytest.raises(ConfigurationError, match="health_check.port"):
        WorkerHealthCheckConfig(port=70000)


def test_cli_logging_is_redacted_json_on_stdout(
    capsys: pytest.CaptureFixture[str], restore_logging: None
) -> None:
    configure_logging("info")
    worker_log = logging.getLogger("taiyiagent.worker")
    worker_log.info("connecting wss://h/x?__TOKEN__=abc123 ready")
    logging.getLogger("taiyiagent.collaboration.client").warning("Authorization: Bearer s3cret")
    worker_log.debug("hidden")
    try:
        raise RuntimeError("api_key=xyz789")
    except RuntimeError:
        worker_log.exception("boom")

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["level"] for line in lines] == ["INFO", "WARNING", "ERROR"]
    assert lines[0]["logger"] == "taiyiagent.worker"
    assert lines[0]["message"] == "connecting wss://h/x?__TOKEN__=*** ready"
    assert lines[1]["message"] == "Authorization: Bearer ***"
    assert "RuntimeError" in lines[2]["exception"]
    assert "xyz789" not in lines[2]["exception"]
    assert all("timestamp" in line for line in lines)


def test_cli_rejects_unknown_log_level(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LOG_LEVEL", "VERBOSE")
    assert main([]) == 2
    assert "Unsupported LOG_LEVEL" in capsys.readouterr().err
    with pytest.raises(ConfigurationError, match="LOG_LEVEL"):
        configure_logging("VERBOSE")


def test_console_entry_reports_missing_worker_extra() -> None:
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.modules['cryptography'] = None; "
            "from taiyiagent.worker_entry import main; sys.exit(main([]))",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 2
    assert "taiyiflow-sdk[worker]" in completed.stderr
    assert "Traceback" not in completed.stderr


async def test_stop_signal_during_startup_cancels_the_connect_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    module = ModuleType("worker_test_startup")
    module.validator = SimpleNamespace(validate=lambda *args: None)
    sys.modules[module.__name__] = module
    reserved = socket.socket()
    reserved.bind(("127.0.0.1", 0))
    port = reserved.getsockname()[1]
    reserved.close()
    path = tmp_path / "worker.yml"
    path.write_text(
        f"base-url: http://127.0.0.1:{port}\n"
        f"workspace: {tmp_path}\n"
        "auth:\n"
        "  type: api_key\n"
        "  token-secret: TEST_TOKEN\n"
        "identity:\n"
        "  worker-id: worker-1\n"
        "  display-name: Worker\n"
        "execution:\n"
        "  connect-timeout: PT30S\n"
        "extensions:\n"
        "  identity-validator: worker_test_startup:validator\n",
        encoding="utf-8",
    )

    def schedule_stop(
        loop: asyncio.AbstractEventLoop, sig: int, callback: object, *args: object
    ) -> None:
        if sig == signal.SIGTERM:
            loop.call_later(0.3, callback, *args)

    monkeypatch.setenv("TEST_TOKEN", "secret-token")
    monkeypatch.setattr(type(asyncio.get_running_loop()), "add_signal_handler", schedule_stop)
    try:
        with caplog.at_level(logging.INFO, logger="taiyiagent"):
            await asyncio.wait_for(run_worker(path), 15)
    finally:
        sys.modules.pop(module.__name__, None)
    messages = [record.getMessage() for record in caplog.records]
    assert "Worker stopping: signal received" in messages
    assert "Worker stopped: state=offline" in messages
    assert not any(message.startswith("Worker started") for message in messages)


def test_cli_reports_connect_timeout(
    monkeypatch: pytest.MonkeyPatch, restore_logging: None, capsys: pytest.CaptureFixture[str]
) -> None:
    async def fail(config_path: str) -> None:
        raise TimeoutError

    monkeypatch.setattr("taiyiagent.worker.cli.run_worker", fail)
    assert main([]) == 2
    assert "timed out connecting to the platform" in capsys.readouterr().out
