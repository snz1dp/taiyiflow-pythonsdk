from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import logging
import os
import signal
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from ..errors import ConfigurationError, redact
from ..hooks import PermissionHook
from ..tools import OutboxLimits
from .approvals import ApprovalAudit
from .config import WorkerConfig
from .health import HealthServer
from .identity import Ability, WorkerIdentity, WorkerIdentityValidator, WorkerRegistrar
from .subtasks import SubtaskMcpResolver
from .tasks import TaskReporter, WorkerTaskHandler
from .worker import DigitalWorker, WorkerHook

log = logging.getLogger("taiyiagent.worker")

_LOG_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


class _JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": redact(record.getMessage()),
        }
        if record.exc_info is not None:
            payload["exception"] = redact(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    """Route every ``taiyiagent`` log record to stdout as JSON; the library never does this."""
    numeric = _LOG_LEVELS.get(level.strip().upper())
    if numeric is None:
        raise ConfigurationError(f"Unsupported LOG_LEVEL: {level}")
    logger = logging.getLogger("taiyiagent")
    logger.setLevel(numeric)
    logger.propagate = False
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JsonLogFormatter())
    logger.addHandler(handler)


def build_worker(config: WorkerConfig, secrets: Mapping[str, str]) -> DigitalWorker:
    extensions = config.extensions
    identity_validator = cast(
        WorkerIdentityValidator,
        _required(extensions.identity_validator, "identity-validator", "validate"),
    )
    registrar = cast(WorkerRegistrar | None, _optional(extensions.worker_registrar, "register"))
    approval_handler = cast(
        PermissionHook | None, _optional(extensions.approval_handler, "on_permission")
    )
    approval_audit = cast(ApprovalAudit | None, _optional(extensions.approval_audit, "record"))
    task_handler = cast(WorkerTaskHandler | None, _optional(extensions.task_handler, "execute"))
    task_reporter = cast(TaskReporter | None, _optional(extensions.task_reporter, "running"))
    mcp_resolver = cast(
        SubtaskMcpResolver | None, _optional(extensions.subtask_mcp_resolver, "resolve")
    )
    hooks = [cast(WorkerHook, _instance(path, "on_ready")) for path in extensions.hooks]
    identity = (
        WorkerIdentity(config.identity.worker_id, config.identity.display_name)
        if config.identity.worker_id.strip()
        else None
    )
    return DigitalWorker(
        base_url=config.base_url,
        auth=config.create_auth(secrets),
        workspace=config.workspace,
        identity=identity,
        display_name=config.identity.display_name,
        role=config.identity.role,
        abilities=frozenset(Ability(name) for name in config.identity.abilities),
        worker_registrar=registrar,
        identity_validator=identity_validator,
        client_id=config.client_id or None,
        device_id=config.device_id or None,
        state_dir=config.state_dir,
        outbox_limits=OutboxLimits(
            max_entries=config.outbox.max_entries,
            max_entry_bytes=config.outbox.max_entry_bytes,
            max_total_bytes=config.outbox.max_total_bytes,
            max_retries=config.outbox.max_retries,
        ),
        concurrency=config.execution.concurrency,
        recovery_policy=config.recovery_policy,
        permission_policy=config.permission_policy,
        permission_settings=config.permission.to_settings(
            config.permission_policy, config.tools.browser.permission_mode
        ),
        approval_channel=config.approval.channel,
        approval_handler=approval_handler,
        approval_audit=approval_audit,
        task_handler=task_handler,
        task_reporter=task_reporter,
        subtask_mcp_resolver=mcp_resolver,
        worker_hooks=hooks,
        connect_timeout=config.execution.connect_timeout,
        drain_timeout=config.execution.drain_timeout,
        request_timeout=config.execution.request_timeout,
        stream_idle_timeout=config.execution.stream_idle_timeout,
        tool_execution_timeout=config.execution.tool_execution_timeout,
        enable_builtin_tools=config.tools.builtin_tools,
        allowed_shell_commands=config.tools.allowed_shell_commands,
        shell_command_timeout=config.tools.shell.command_timeout,
        enable_media_tools=config.tools.media,
        subtask_max_tasks=config.tools.subtask.max_tasks,
        subtask_max_parallelism=config.tools.subtask.max_parallelism,
        subtask_timeout=config.tools.subtask.timeout,
        skills=config.tools.skills,
        browser_settings=config.tools.browser.create_settings(secrets),
        request_defaults=config.request.create_defaults(),
        instruction_directories=config.request.instruction_directories,
        client_type=cast(
            Literal["web", "device", "cli", "desktop"], config.request.client_type or "device"
        ),
    )


async def run_worker(config_path: str | Path) -> None:
    config = WorkerConfig.load(config_path)
    worker = build_worker(config, dict(os.environ))
    health = (
        HealthServer(
            worker.health_status, host=config.health_check.host, port=config.health_check.port
        )
        if config.health_check.port
        else None
    )
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_name in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signal_name, stopped.set)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        if health is not None:
            await health.start()
        if await _start_unless_stopped(worker, stopped):
            log.info(
                "Worker started: worker_id=%s client_id=%s",
                worker.identity.worker_id if worker.identity else None,
                worker.client_id,
            )
        stop_waiter = asyncio.create_task(stopped.wait())
        offline_waiter = asyncio.create_task(worker.wait())
        try:
            await asyncio.wait(
                {stop_waiter, offline_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for waiter in (stop_waiter, offline_waiter):
                waiter.cancel()
            await asyncio.gather(stop_waiter, offline_waiter, return_exceptions=True)
        log.info(
            "Worker stopping: %s",
            "signal received" if stopped.is_set() else "worker went offline",
        )
    finally:
        try:
            await worker.aclose()
            log.info("Worker stopped: state=%s", worker.state.value)
        finally:
            if health is not None:
                await health.aclose()


async def _start_unless_stopped(worker: DigitalWorker, stopped: asyncio.Event) -> bool:
    """Return False when a stop signal cancelled the start before it completed."""
    start_task = asyncio.create_task(worker.start())
    stop_task = asyncio.create_task(stopped.wait())
    try:
        await asyncio.wait({start_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        if stop_task.done() and not start_task.done():
            start_task.cancel()
        await asyncio.gather(start_task, return_exceptions=True)
        if start_task.cancelled():
            return False
        start_task.result()
        return True
    finally:
        for task in (start_task, stop_task):
            task.cancel()
        await asyncio.gather(start_task, stop_task, return_exceptions=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="taiyiagent-worker")
    parser.add_argument(
        "--config",
        default=os.environ.get("TAIYIFLOW_WORKER_CONFIG", "worker.yml"),
        help="Worker YAML configuration path",
    )
    arguments = parser.parse_args(argv)
    try:
        configure_logging(os.environ.get("LOG_LEVEL", "INFO"))
    except ConfigurationError as exc:
        print(f"Worker failed: {exc}", file=sys.stderr)
        return 2
    try:
        asyncio.run(run_worker(arguments.config))
    except ConfigurationError as exc:
        log.error("Worker failed: %s", exc)
        return 2
    except TimeoutError:
        log.error("Worker failed: timed out connecting to the platform")
        return 2
    except OSError as exc:
        log.error("Worker failed: %s", redact(exc))
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


def _optional(path: str, method: str) -> object | None:
    return _instance(path, method) if path.strip() else None


def _required(path: str, name: str, method: str) -> object:
    if not path.strip():
        raise ConfigurationError(f"extensions.{name} is required")
    return _instance(path, method)


def _instance(path: str, method: str) -> object:
    if not path.strip():
        raise ConfigurationError("Extension path is required")
    module_name, separator, attribute_name = path.partition(":")
    if not separator:
        module_name, separator, attribute_name = path.rpartition(".")
    if not module_name or not attribute_name:
        raise ConfigurationError(f"Invalid extension path: {path}")
    try:
        value: Any = getattr(importlib.import_module(module_name), attribute_name)
        if isinstance(value, type):
            value = value()
    except (ImportError, AttributeError, TypeError) as exc:
        raise ConfigurationError(f"Unable to load extension: {path}") from exc
    if not callable(getattr(value, method, None)):
        raise ConfigurationError(f"Extension {path} does not provide {method}()")
    return cast(object, value)


if __name__ == "__main__":
    raise SystemExit(main())
