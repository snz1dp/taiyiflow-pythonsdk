"""联调项映射运行器：把 plans/002 第 7 节 #17–#25 映射为可执行验证。

每一项标注三类状态之一：
- CLIENT-VERIFIABLE：可客户端独立验证（REST 契约面、既有集成用例）。
- NEEDS-PLATFORM：需平台侧触发（调度派发、优雅停机、Worker 派单、断连注入），
  脚本只列出人工/半自动步骤与判定口径，不伪造结果。
- 既有 pytest 联调用例：映射到 tests/integration/ 下对应用例，可选执行。

用法：
    .venv/bin/python scripts/integration/run_alignment_checks.py            # 汇总报告
    .venv/bin/python scripts/integration/run_alignment_checks.py --only 25  # 仅某项
    .venv/bin/python scripts/integration/run_alignment_checks.py --run-tests # 附带跑集成用例
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

CLIENT_VERIFIABLE = "CLIENT-VERIFIABLE"
NEEDS_PLATFORM = "NEEDS-PLATFORM"


@dataclass
class AlignmentItem:
    number: str
    title: str
    phase: str
    kind: str  # CLIENT-VERIFIABLE / NEEDS-PLATFORM
    pytest_files: list[str] = field(default_factory=list)
    client_probes: str = ""  # 客户端可验证的探针说明
    platform_steps: str = ""  # 需平台侧触发的人工步骤与判定口径


# 映射依据：plans/002-python-sdk-upstream-alignment.md 第 7 节联调登记表，
# 以及各 Phase 实施记录中登记的测试缺口与真实平台行为项。
ITEMS: list[AlignmentItem] = [
    AlignmentItem(
        "17",
        "schedule 终态 WS 回报五种状态与 WS 失败后的补传",
        "Phase 24",
        NEEDS_PLATFORM,
        pytest_files=["tests/integration/test_worker_lifecycle.py"],
        client_probes="REST 契约面：schedule CRUD 往返（probe_rest_contract.py）。",
        platform_steps=(
            "需平台侧派发定时任务并观察协同 WS 终态回报（success/failed/timeout/cancelled/"
            "unknown 五种）。判定口径：每种终态经 WS 封套回报且含 task_id；WS 不可达时"
            "走 REST 补传（TaskReporter.timeout 含 duration_ms）。客户端无法单独注入派发。"
        ),
    ),
    AlignmentItem(
        "18",
        "服务端优雅停机：冻结事件、关闭带 run_finished:true、1012、恢复",
        "Phase 24",
        NEEDS_PLATFORM,
        pytest_files=["tests/integration/test_execution_control.py"],
        client_probes="",
        platform_steps=(
            "需后端配合触发优雅停机：下发冻结事件、WS 关闭码 1012 且带 run_finished:true。"
            "判定口径：SDK 冻结后 run_finished:true 不再判 DONE、retry_after 退避下限生效、"
            "识别 1012 关闭码。需后端侧停机编排，客户端无法单独触发。"
        ),
    ),
    AlignmentItem(
        "19",
        "断连期间任务保持运行并在重连后完成",
        "Phase 24",
        NEEDS_PLATFORM,
        pytest_files=["tests/integration/test_execution_control.py"],
        client_probes="",
        platform_steps=(
            "需在任务运行中断开网络/WS，观察 remote_task 保持 RUNNING（300 秒等待上限），"
            "重连后任务继续完成。判定口径：断连不误判失败、重连后对账恢复。需人工注入断连。"
        ),
    ),
    AlignmentItem(
        "20",
        "定时任务取消（进行中、派发前、重复）与取消补投",
        "Phase 24",
        CLIENT_VERIFIABLE,
        pytest_files=["tests/integration/test_worker_lifecycle.py"],
        client_probes=(
            "REST 契约面：schedule 列表 + CRUD 往返（probe_rest_contract.py）。"
            "取消补投（cancel_all 纳入 schedule）需平台派发后验证。"
        ),
        platform_steps=(
            "取消补投的完整闭环需平台侧派发任务后触发取消：进行中取消、派发前取消、重复取消。"
            "判定口径：schedule_task.cancel 与取消补投（cancel_all 纳入 schedule）语义正确。"
        ),
    ),
    AlignmentItem(
        "21",
        "网关登录页返回时的凭证失效重试",
        "Phase 24",
        NEEDS_PLATFORM,
        pytest_files=[],
        client_probes=(
            "直连后端不经过网关登录页；本项仅在网关部署下可验。"
            "JSON 调用 2xx 非 JSON 响应体与任意调用 302 按 401 处理并触发一次换牌。"
        ),
        platform_steps=(
            "需网关侧返回登录页（302/登录路径）以触发凭证失效重试。判定口径：命中登录路径"
            "片段时按 401 处理并触发一次换牌，不静默通过。直连后端无法复现网关 302 形态。"
        ),
    ),
    AlignmentItem(
        "22",
        "tyac- 接入凭证全链路：握手、就绪 principal_id、chat 注入、principals 本地拒绝",
        "Phase 25",
        NEEDS_PLATFORM,
        pytest_files=["tests/integration/test_collaboration.py"],
        client_probes=("需 tyac- 前缀接入凭证；直连场景用占位键无法验证 tyac- 链路。"),
        platform_steps=(
            "需平台签发 tyac- 接入凭证。判定口径：握手类型按认证形态推导（API Key/JWT 缺省 "
            "agentbot）、就绪 principal_id 注入、chat 携带 principal_id/actor_principal_id、"
            "tyac- 下 principals 本地拒绝。需真实 tyac- 凭证。"
        ),
    ),
    AlignmentItem(
        "23",
        "todo 派发、附件、来源主体转发、通知回调与 task_result 对账",
        "Phase 25",
        NEEDS_PLATFORM,
        pytest_files=[
            "tests/integration/test_notifications.py",
            "tests/integration/test_collaboration.py",
        ],
        client_probes=(
            "REST 契约面：notifications/recent 可达（probe_rest_contract.py 已 PASS）。"
        ),
        platform_steps=(
            "需平台侧派发 todo 任务并触发通知。判定口径：子会话标识、附件、request_mode 校验、"
            "跨 flow 守卫、来源主体两步探针转发、WorkerHook.on_notification 与 task_result "
            "只读对账（去重 1000、失败冷却 60 秒）。需平台派发编排。"
        ),
    ),
    AlignmentItem(
        "24",
        "request_user_action 挂起与浏览器登录页提示",
        "Phase 27",
        NEEDS_PLATFORM,
        pytest_files=[
            "tests/integration/test_tool_suspend.py",
            "tests/integration/test_browser_tools.py",
        ],
        client_probes=(
            "浏览器登录页探测：navigate/tabs_create/click 命中登录路径时结果变为「JSON + 提示」"
            "文本（需浏览器能力与登录页 URL）。"
        ),
        platform_steps=(
            "需平台 feature_flags.support_suspend 门控开启后触发 request_user_action 挂起。"
            "判定口径：挂起形成 SUSPEND 终态、检查点终态三态区分、回填/查询/投票 REST 客户端、"
            "waiting 恢复对账。浏览器登录页提示需真实 SSO 登录页。"
        ),
    ),
    AlignmentItem(
        "25",
        "协同握手 device-name、就绪超时文案与错误摘要、工作区扫描审计",
        "Phase 26",
        NEEDS_PLATFORM,
        pytest_files=["tests/integration/test_collaboration.py"],
        client_probes=(
            "工作区扫描审计（scan_workspace/fileOperations 与 file_operations/workspace_audit）"
            "为客户端本地行为，可由集成用例覆盖；解释器与构建类命令缺省开启扫描。"
        ),
        platform_steps=(
            "协同握手 device-name 需真实协同 WS 握手；就绪超时文案与错误摘要需平台就绪延迟。"
            "判定口径：握手携带 device-name、就绪超时给出提示文案、连接错误带摘要。"
            "工作区扫描审计可客户端验证（既有 test_workspace_audit / test_shell_workspace_audit）。"
        ),
    ),
]


def _env_ready() -> bool:
    return all(
        os.environ.get(name, "").strip()
        for name in ("TAIYIFLOW_BASE_URL", "TAIYIFLOW_API_KEY", "TAIYIFLOW_FLOW_ID")
    )


def _run_pytest(files: list[str]) -> tuple[int, str]:
    """运行映射的集成用例，返回 (exit_code, 摘要)。"""
    env = os.environ.copy()
    env.setdefault("TAIYIFLOW_IT_CLIENT_TYPE", "desktop")
    cmd = [
        str(_REPO_ROOT / ".venv" / "bin" / "python"),
        "-m",
        "pytest",
        *files,
        "-m",
        "integration",
        "-o",
        "addopts=",
        "-q",
        "--tb=line",
    ]
    # 固定运行仓库内 pytest，命令元素均来自本脚本常量与映射表，非外部输入。
    proc = subprocess.run(  # noqa: S603
        cmd, cwd=_REPO_ROOT, env=env, capture_output=True, text=True, timeout=900
    )
    tail = "\n".join(proc.stdout.strip().splitlines()[-5:])
    return proc.returncode, tail


def main() -> int:
    parser = argparse.ArgumentParser(description="联调项映射运行器")
    parser.add_argument("--only", help="仅处理指定编号（如 25）")
    parser.add_argument(
        "--run-tests", action="store_true", help="附带运行映射的 pytest 集成用例（需环境变量就绪）"
    )
    args = parser.parse_args()

    items = [i for i in ITEMS if not args.only or i.number == args.only]
    if not items:
        print(f"未找到编号 {args.only} 的联调项。")
        return 2

    env_ready = _env_ready()
    print("=" * 72)
    print("联调项映射报告（plans/002 第 7 节 #17–#25）")
    print("=" * 72)
    print(f"环境变量就绪：{'是' if env_ready else '否（集成用例将跳过）'}")
    print(f"Flow：{os.environ.get('TAIYIFLOW_FLOW_ID', '(未设置)')}")
    print(f"Base URL：{os.environ.get('TAIYIFLOW_BASE_URL', '(未设置)')}")
    print("-" * 72)

    needs_platform = 0
    client_verifiable = 0
    for item in items:
        tag = "🔧 需平台触发" if item.kind == NEEDS_PLATFORM else "✅ 可客户端验证"
        if item.kind == NEEDS_PLATFORM:
            needs_platform += 1
        else:
            client_verifiable += 1
        print(f"\n#{item.number} [{item.phase}] {item.title}")
        print(f"   分类：{tag}")
        if item.client_probes:
            print(f"   客户端探针：{item.client_probes}")
        if item.platform_steps:
            print(f"   平台步骤/判定口径：{item.platform_steps}")
        if item.pytest_files:
            print(f"   映射集成用例：{', '.join(item.pytest_files)}")
            if args.run_tests and env_ready:
                code, tail = _run_pytest(item.pytest_files)
                status = "PASS" if code == 0 else "FAIL/SKIP"
                print(f"   → 用例执行 [{status}]：{tail}")

    print("\n" + "-" * 72)
    print(f"合计 {len(items)} 项：可客户端验证 {client_verifiable}，需平台触发 {needs_platform}")
    print("说明：NEEDS-PLATFORM 项需平台侧编排（派发/停机/断连/凭证）后由使用方核实，")
    print("      本脚本不伪造其结果；CLIENT-VERIFIABLE 项可结合 probe_rest_contract.py")
    print("      与映射集成用例在真实后端上验证。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
