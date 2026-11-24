"""真实环境联调脚本的共享 fixture。

前置条件：TAIYIFLOW_BASE_URL、TAIYIFLOW_API_KEY、TAIYIFLOW_FLOW_ID 三个环境变量。
任一缺失时全部联调用例跳过，不访问网络。可选 TAIYIFLOW_IT_TIMEOUT（秒）覆盖单步超时。
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from taiyiagent import TaiyiAgent
from tests.integration.support import IntegrationSettings, build_agent, optional

REQUIRED_VARIABLES = ("TAIYIFLOW_BASE_URL", "TAIYIFLOW_API_KEY", "TAIYIFLOW_FLOW_ID")
DEFAULT_TIMEOUT_SECONDS = 120.0


@pytest.fixture
def settings() -> IntegrationSettings:
    missing = [name for name in REQUIRED_VARIABLES if not os.environ.get(name, "").strip()]
    if missing:
        pytest.skip(f"integration tests need {', '.join(missing)}")
    return IntegrationSettings(
        base_url=os.environ["TAIYIFLOW_BASE_URL"].strip(),
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ["TAIYIFLOW_FLOW_ID"].strip(),
    )


@pytest.fixture
def time_budget() -> float:
    return float(optional("TAIYIFLOW_IT_TIMEOUT") or DEFAULT_TIMEOUT_SECONDS)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    return path


@pytest.fixture
async def agent(settings: IntegrationSettings, workspace: Path) -> AsyncIterator[TaiyiAgent]:
    async with build_agent(settings, workspace) as instance:
        yield instance
