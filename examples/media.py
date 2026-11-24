"""文档与图片理解：把会话 workspace 内的文件交给平台的媒体 Flow 解析。

对话中由模型发起的调用走同一条权限、Hook 与结果回报链；这里直接调用插件，只用于演示参数与返回结构。
"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from typing import Any

from taiyiagent import TaiyiAgent, ToolCall
from taiyiagent.plugins import ToolExecutionContext

MEDIA = (
    ("document_unstructured", "TAIYIFLOW_MEDIA_DOCUMENT"),
    ("image_understanding", "TAIYIFLOW_MEDIA_IMAGE"),
)


def _summary(result: Any) -> str:
    if not isinstance(result, dict):
        return str(result)
    text = result.get("text")
    return text if isinstance(text, str) else f"解析出 {result.get('count', 0)} 个片段"


async def main() -> None:
    selected = [(tool, os.environ[name]) for tool, name in MEDIA if os.environ.get(name)]
    if not selected:
        raise SystemExit("请设置 TAIYIFLOW_MEDIA_DOCUMENT 或 TAIYIFLOW_MEDIA_IMAGE")

    async with TaiyiAgent(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ["TAIYIFLOW_FLOW_ID"],
        workspace=Path(os.environ.get("TAIYIFLOW_WORKSPACE", "./workspace")),
        enable_builtin_tools=False,
        enable_media_tools=True,
    ) as agent:
        flow_id = await agent.resolve_flow_id()
        session = agent.session()
        workspace = agent.workspace_for(flow_id, session.session_id)
        context = ToolExecutionContext(
            session_id=session.session_id, flow_id=flow_id, workspace=workspace
        )
        for tool, source in selected:
            target = workspace / Path(source).name
            await asyncio.to_thread(shutil.copyfile, source, target)
            call = ToolCall(id=f"example-{tool}", name=tool, arguments={"path": target.name})
            result = await agent.plugins.execute(context, call)
            if result.success:
                print(f"{tool}: {_summary(result.result)}")
            else:
                print(f"{tool}: 失败，{result.error}")


if __name__ == "__main__":
    asyncio.run(main())
