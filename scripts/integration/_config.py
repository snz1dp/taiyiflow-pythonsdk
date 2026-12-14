"""真实平台联调脚本的共享配置加载。

从环境变量读取后端连接配置，复用 tests/integration/support.py 的
``build_agent`` / ``direct_credential_headers``，确保探针走与联调用例
完全一致的鉴权链路（直连身份头或网关令牌），不重复实现。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

# 允许脚本在仓库根目录下直接运行：把仓库根加入 sys.path。
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tests.integration.support import IntegrationSettings, build_agent  # noqa: E402

REQUIRED_VARIABLES = ("TAIYIFLOW_BASE_URL", "TAIYIFLOW_API_KEY", "TAIYIFLOW_FLOW_ID")


@dataclass(frozen=True)
class ProbeConfig:
    settings: IntegrationSettings
    workspace: Path


def load_config(workspace: Path | None = None) -> ProbeConfig:
    """读取并校验联调配置；缺失必需变量时抛出 SystemExit 并给出提示。"""
    missing = [name for name in REQUIRED_VARIABLES if not os.environ.get(name, "").strip()]
    if missing:
        raise SystemExit(
            "缺少必需环境变量：" + ", ".join(missing) + "\n直连后端示例：\n"
            "  TAIYIFLOW_BASE_URL=http://127.0.0.1:7860\n"
            "  TAIYIFLOW_API_KEY=direct-it-key\n"
            "  TAIYIFLOW_FLOW_ID=<flow-id>\n"
            "  TAIYIFLOW_IT_CREDENTIAL_HEADERS='X-Credential-Username=root;"
            "X-Credential-Userid=100000'\n"
        )
    settings = IntegrationSettings(
        base_url=os.environ["TAIYIFLOW_BASE_URL"].strip(),
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ["TAIYIFLOW_FLOW_ID"].strip(),
    )
    ws = workspace or (_REPO_ROOT / ".snz1dp" / "integration-workspace")
    ws.mkdir(parents=True, exist_ok=True)
    return ProbeConfig(settings=settings, workspace=ws)


def make_agent(config: ProbeConfig, **options: object):
    """构造一个已配置鉴权的 TaiyiAgent（调用方负责 aclose）。"""
    return build_agent(config.settings, config.workspace, **options)
