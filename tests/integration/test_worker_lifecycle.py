"""联调 #6：Worker 身份、认证换牌、审批审计、产物上传与重启恢复（计划 7.2）。

前置条件：TAIYIFLOW_IT_WORKER_ID（平台已登记的 workerId）。持久令牌用例另需
TAIYIFLOW_IT_PERSISTENT_TOKEN，可选 TAIYIFLOW_IT_PERSISTENT_DEVICE_ID（默认 it-device）。
预期：身份按声明登记；换牌后 generation 至多增加一次；本地审批必须落审计；产物可上传；
同一 state_dir 重启可重新连接。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from taiyiagent import (
    PermissionDecision,
    PermissionHook,
    PermissionPolicy,
    PermissionResult,
    ToolCall,
    ToolExecutionError,
)
from tests.integration.conftest import IntegrationSettings
from tests.integration.support import build_agent, optional

pytest.importorskip("cryptography", reason="worker extra is required")

from taiyiagent.worker import (  # noqa: E402
    Ability,
    ApprovalChannel,
    DigitalWorker,
    EncryptedFileCredentialStore,
    WorkerApprovalHook,
    WorkerAuth,
    WorkerIdentity,
    WorkerRole,
)

pytestmark = pytest.mark.integration


class _AcceptIdentity:
    def validate(
        self, identity: WorkerIdentity, role: WorkerRole, abilities: frozenset[Ability]
    ) -> None:
        return None


def _worker_id() -> str:
    return optional("TAIYIFLOW_IT_WORKER_ID") or pytest.skip(
        "需要 TAIYIFLOW_IT_WORKER_ID（平台已登记的 workerId）"
    )


def _worker(
    settings: IntegrationSettings, workspace: Path, state_dir: Path, auth: WorkerAuth
) -> DigitalWorker:
    return DigitalWorker(
        base_url=settings.base_url,
        auth=auth,
        workspace=workspace,
        identity=WorkerIdentity(_worker_id(), "taiyiflow-it-worker"),
        abilities=frozenset({Ability.files()}),
        identity_validator=_AcceptIdentity(),
        state_dir=state_dir,
        enable_builtin_tools=False,
    )


async def test_declared_identity_connects_and_restart_recovers(
    settings: IntegrationSettings, workspace: Path
) -> None:
    state_dir = workspace.parent / "state"
    auth = WorkerAuth.api_key(settings.api_key)
    async with _worker(settings, workspace, state_dir, auth) as worker:
        assert worker.is_connected
        assert worker.identity is not None and worker.identity.worker_id == _worker_id()
        assert worker.client_id
        assert auth.generation == 1, "API Key 认证只应认证一次"

    restarted_auth = WorkerAuth.api_key(settings.api_key)
    async with _worker(settings, workspace, state_dir, restarted_auth) as restarted:
        assert restarted.is_connected, "同一 state_dir 重启后未能重新连接"


async def test_persistent_token_exchange_happens_at_most_twice(
    settings: IntegrationSettings, workspace: Path
) -> None:
    token = optional("TAIYIFLOW_IT_PERSISTENT_TOKEN") or pytest.skip(
        "需要 TAIYIFLOW_IT_PERSISTENT_TOKEN（平台签发的持久令牌）"
    )
    state_dir = workspace.parent / "state"
    store = EncryptedFileCredentialStore(
        state_dir / "credentials.enc", state_dir / "credential.key", workspace=workspace
    )
    auth = WorkerAuth.persistent_token(
        token, optional("TAIYIFLOW_IT_PERSISTENT_DEVICE_ID") or "it-device", store
    )
    async with _worker(settings, workspace, state_dir, auth) as worker:
        assert worker.is_connected
    assert 1 <= auth.generation <= 2, f"认证换牌次数异常：generation={auth.generation}"
    stored = store.load()
    assert stored is not None and stored.access_token, "换牌结果未写入加密凭证存储"
    assert token not in (state_dir / "credentials.enc").read_bytes().decode("latin-1")


def _artifact(workspace: Path) -> Path:
    artifact = workspace / "artifact.txt"
    artifact.write_text("taiyiflow it artifact\n", encoding="utf-8")
    return artifact


async def test_artifact_upload(settings: IntegrationSettings, workspace: Path) -> None:
    _worker_id()
    artifact = await asyncio.to_thread(_artifact, workspace)
    async with build_agent(settings, workspace) as agent:
        session_id = agent.session().session_id
        auth = WorkerAuth.api_key(settings.api_key)
        async with _worker(settings, workspace, workspace.parent / "state", auth) as worker:
            uploaded = await worker.upload_artifact(agent.flow_id or "", session_id, artifact)
    assert uploaded.flow_id == (agent.flow_id or "")
    assert uploaded.file_path, "平台未返回上传后的文件路径"


class _Audit:
    def __init__(self) -> None:
        self.records: list[tuple[str, str, PermissionDecision]] = []

    def record(self, session_id: str, tool_call: ToolCall, decision: PermissionDecision) -> None:
        self.records.append((session_id, tool_call.id, decision))


class _Allow(PermissionHook):
    async def evaluate(self, session_id: str, tool_call: ToolCall) -> PermissionResult:
        return PermissionResult(PermissionDecision.ALLOW)


async def test_local_approval_requires_and_records_platform_audit() -> None:
    """纯 SDK 前置检查：本地审批通道缺少审计适配器时必须拒绝放行。"""
    call = ToolCall(id="call-audit", name="write_file", arguments={"path": "a.txt"})
    unaudited = WorkerApprovalHook(
        PermissionPolicy.CONFIRM, ApprovalChannel.LOCAL, approval_handler=_Allow()
    )
    with pytest.raises(ToolExecutionError):
        await unaudited.evaluate("session-audit", call)

    audit = _Audit()
    audited = WorkerApprovalHook(
        PermissionPolicy.CONFIRM,
        ApprovalChannel.LOCAL,
        approval_handler=_Allow(),
        approval_audit=audit,
    )
    decision = await audited.evaluate("session-audit", call)
    assert decision.decision is PermissionDecision.ALLOW
    assert audit.records == [("session-audit", "call-audit", PermissionDecision.ALLOW)]
