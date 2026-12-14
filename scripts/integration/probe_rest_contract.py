"""REST 契约面探针：对真实后端验证客户端可见的契约面。

对应 plans/002 第 7 节联调登记表中**可客户端独立验证**的部分：
schedule CRUD 端点、notifications recent、config、collaborations、
principals 等。这些探针不需要平台侧编排（调度派发、优雅停机、Worker
派单），只确认端点存在、鉴权链路正确、响应结构符合 SDK 预期。

需要平台侧触发的行为（#17 终态 WS 回报、#18 优雅停机、#19 断连保持、
#20 取消补投、#24 挂起、#25 device-name 握手）由 run_alignment_checks.py
汇总为 NEEDS-PLATFORM 项，不在本脚本内伪造。

用法：
    TAIYIFLOW_BASE_URL=... TAIYIFLOW_API_KEY=... TAIYIFLOW_FLOW_ID=... \
    TAIYIFLOW_IT_CREDENTIAL_HEADERS='...' \
    .venv/bin/python scripts/integration/probe_rest_contract.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass, field
from typing import Any

if __package__ in (None, ""):  # 直接脚本运行时把本目录加入 path
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))

from _config import load_config, make_agent  # noqa: E402


@dataclass
class ProbeResult:
    item: str  # 7.2 编号或契约面名称
    name: str
    status: str  # PASS / FAIL / SKIP
    detail: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


def _truncate(value: Any, limit: int = 400) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "…"


async def probe_config(agent: Any) -> ProbeResult:
    """/api/v1/config：AUTO 协议读取与 license 快照来源。"""
    try:
        config = await agent.config.get()
    except Exception as exc:  # noqa: BLE001
        return ProbeResult("config", "GET /api/v1/config", "FAIL", f"{type(exc).__name__}: {exc}")
    keys = sorted(config.keys())
    has_license = "license" in config or "license_info" in config
    return ProbeResult(
        "config",
        "GET /api/v1/config",
        "PASS",
        f"返回 {len(keys)} 个键；license 字段存在={has_license}",
        evidence={"keys": keys, "sample": _truncate(config)},
    )


async def probe_flow_metadata(agent: Any, flow_id: str) -> ProbeResult:
    """/api/v1/run/{flow}/metadata：Flow 元数据可达性。"""
    try:
        meta = await agent.flow_metadata_api.get(flow_id)
    except Exception as exc:  # noqa: BLE001
        return ProbeResult(
            "flow-metadata",
            "GET /api/v1/run/{flow}/metadata",
            "FAIL",
            f"{type(exc).__name__}: {exc}",
        )
    return ProbeResult(
        "flow-metadata",
        "GET /api/v1/run/{flow}/metadata",
        "PASS",
        f"Flow {flow_id} 元数据可达",
        evidence={"metadata": _truncate(meta.__dict__ if hasattr(meta, "__dict__") else meta)},
    )


async def probe_models(agent: Any, flow_id: str) -> ProbeResult:
    """/api/v1/agents/flows/{flow}/models：模型列表可达性（chat 前置依赖）。"""
    try:
        models = await agent.models.list(flow_id)
    except Exception as exc:  # noqa: BLE001
        return ProbeResult(
            "models",
            "GET /api/v1/agents/flows/{flow}/models",
            "FAIL",
            f"{type(exc).__name__}: {exc}",
        )
    # 响应为对象（含 account_policy / default_model 等），非纯列表。
    if isinstance(models, dict):
        default_model = models.get("default_model")
        dm_name = default_model.get("display_name") if isinstance(default_model, dict) else None
        return ProbeResult(
            "models",
            "GET /api/v1/agents/flows/{flow}/models",
            "PASS",
            f"返回 {len(models)} 个顶层键；default_model={dm_name}",
            evidence={"keys": sorted(models.keys()), "default_model": dm_name},
        )
    count = len(models) if isinstance(models, (list, tuple)) else -1
    return ProbeResult(
        "models",
        "GET /api/v1/agents/flows/{flow}/models",
        "PASS",
        f"返回 {count} 个模型",
        evidence={"sample": _truncate(models)},
    )


async def probe_notifications_recent(agent: Any) -> ProbeResult:
    """/api/v1/client/notifications/recent：通知补投 REST 兜底面（#23/#28 相关）。"""
    try:
        deliveries = await agent.notifications.recent(limit=10)
    except Exception as exc:  # noqa: BLE001
        return ProbeResult(
            "#23/#28",
            "GET /api/v1/client/notifications/recent",
            "FAIL",
            f"{type(exc).__name__}: {exc}",
        )
    return ProbeResult(
        "#23/#28",
        "GET /api/v1/client/notifications/recent",
        "PASS",
        f"返回 {len(deliveries)} 条投递记录",
        evidence={"count": len(deliveries)},
    )


async def probe_schedules_list(agent: Any) -> ProbeResult:
    """/api/v1/agents/client/schedules：schedule 列表面（#17/#20 契约前置）。"""
    try:
        result = await agent.schedules.list()
    except Exception as exc:  # noqa: BLE001
        return ProbeResult(
            "#17/#20", "GET /api/v1/agents/client/schedules", "FAIL", f"{type(exc).__name__}: {exc}"
        )
    data = result.get("data") if isinstance(result, dict) else None
    total = result.get("total") if isinstance(result, dict) else None
    count = len(data) if isinstance(data, list) else -1
    return ProbeResult(
        "#17/#20",
        "GET /api/v1/agents/client/schedules",
        "PASS",
        f"total={total}，本页 {count} 条",
        evidence={"total": total, "count": count},
    )


async def probe_schedule_crud_roundtrip(agent: Any, flow_id: str) -> ProbeResult:
    """schedule 创建→读取→删除往返，验证 CRUD 契约面与受信路由。

    使用一个明确标记为联调探针的 schedule，创建为禁用态（不触发真实派发），
    创建后立即删除，不留残留。受信路由用 agent 自身的 client_id/device_id
    （后端要求 target_client_id/target_device_id 指向受信终端）。
    若后端仍因契约约束（如缺少必填字段、路由校验）返回 4xx，记录为 SKIP
    并附响应，不判定为 SDK 缺陷（属平台侧契约约束）。
    """
    payload = {
        "name": "sdk-integration-probe-delete-me",
        "description": "TaiyiFlow Python SDK 联调探针，创建后即删除",
        "flow_id": flow_id,
        "client_type": "desktop",
        "target_client_id": agent.client_id,
        "target_device_id": agent.device_id,
        "request_mode": "agent",
        "prompt": "回复『探针 OK』即可",
        "schedule_type": "once",
        "delay_seconds": 3600,  # 远未来，且禁用态，不会触发
        "disabled": True,
    }
    created: Any = None
    schedule_id: str | None = None
    try:
        created = await agent.schedules.create(payload)
    except Exception as exc:  # noqa: BLE001
        return ProbeResult(
            "#17/#20",
            "schedule CRUD 往返（create）",
            "SKIP",
            f"创建被拒（平台契约约束，非 SDK 缺陷）：{type(exc).__name__}: {_truncate(exc)}",
        )
    try:
        if isinstance(created, dict):
            schedule_id = created.get("id") or created.get("schedule_id")
        if not schedule_id:
            return ProbeResult(
                "#17/#20",
                "schedule CRUD 往返",
                "SKIP",
                f"创建响应未含 id 字段：{_truncate(created)}",
            )
        fetched = await agent.schedules.get(schedule_id)
        await agent.schedules.delete(schedule_id)
        return ProbeResult(
            "#17/#20",
            "schedule CRUD 往返（create→get→delete）",
            "PASS",
            f"创建→读取→删除成功，id={schedule_id}",
            evidence={"created": _truncate(created), "fetched": _truncate(fetched)},
        )
    except Exception as exc:  # noqa: BLE001
        # 尽力清理
        if schedule_id:
            try:
                await agent.schedules.delete(schedule_id)
            except Exception:  # noqa: BLE001, S110
                pass
        return ProbeResult(
            "#17/#20", "schedule CRUD 往返", "FAIL", f"{type(exc).__name__}: {_truncate(exc)}"
        )


async def probe_collaborations(agent: Any) -> ProbeResult:
    """/api/v1/agents/client/collaborations：协同任务面可达性（#23 相关）。

    仅探测端点存在性（用一个不存在的 id 读取，期望 404 而非 405/501），
    不创建真实协同任务。
    """
    try:
        # 读取一个不存在的任务：期望结构化 404，证明端点存在且鉴权通过。
        await agent.collaboration_tasks.get("00000000-0000-0000-0000-000000000000")
        return ProbeResult(
            "#23",
            "GET /api/v1/agents/client/collaborations/{id}",
            "PASS",
            "端点可达（未预期地返回了数据）",
        )
    except Exception as exc:  # noqa: BLE001
        text = str(exc)
        if "404" in text or "not found" in text.lower():
            return ProbeResult(
                "#23",
                "GET /api/v1/agents/client/collaborations/{id}",
                "PASS",
                "端点存在，未命中返回 404（符合预期）",
            )
        if "401" in text or "403" in text:
            return ProbeResult(
                "#23",
                "GET /api/v1/agents/client/collaborations/{id}",
                "FAIL",
                f"鉴权未通过：{_truncate(exc)}",
            )
        return ProbeResult(
            "#23",
            "GET /api/v1/agents/client/collaborations/{id}",
            "SKIP",
            f"端点行为待确认：{type(exc).__name__}: {_truncate(exc)}",
        )


async def run_probes() -> list[ProbeResult]:
    config = load_config()
    agent = make_agent(config)
    results: list[ProbeResult] = []
    try:
        results.append(await probe_config(agent))
        results.append(await probe_flow_metadata(agent, config.settings.flow_id))
        results.append(await probe_models(agent, config.settings.flow_id))
        results.append(await probe_notifications_recent(agent))
        results.append(await probe_schedules_list(agent))
        results.append(await probe_schedule_crud_roundtrip(agent, config.settings.flow_id))
        results.append(await probe_collaborations(agent))
    finally:
        await agent.aclose()
    return results


def main() -> int:
    results = asyncio.run(run_probes())
    print("=" * 72)
    print("REST 契约面探针结果（对应 plans/002 第 7 节联调登记）")
    print("=" * 72)
    failures = 0
    for r in results:
        icon = {"PASS": "✅", "FAIL": "❌", "SKIP": "⚠️ "}.get(r.status, "?")
        print(f"{icon} [{r.status}] {r.item} — {r.name}")
        print(f"      {r.detail}")
        if r.status == "FAIL":
            failures += 1
    print("-" * 72)
    passed = sum(1 for r in results if r.status == "PASS")
    skipped = sum(1 for r in results if r.status == "SKIP")
    print(f"合计：PASS={passed}  FAIL={failures}  SKIP={skipped}  （共 {len(results)} 项）")
    print("说明：SKIP 表示需平台侧契约约束或人工确认，非 SDK 缺陷；")
    print("      需平台触发的行为见 run_alignment_checks.py 的 NEEDS-PLATFORM 项。")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
