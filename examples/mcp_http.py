"""接入 Streamable HTTP MCP：列出工具、注册为 SDK 工具，并在对话中由模型调用。"""

from __future__ import annotations

import asyncio
import os

from taiyiagent import StreamableHttpMcpClient, TaiyiAgent


async def main() -> None:
    token = os.environ.get("TAIYIFLOW_MCP_TOKEN", "")
    client = StreamableHttpMcpClient(
        os.environ["TAIYIFLOW_MCP_URL"],
        headers={"Authorization": f"Bearer {token}"} if token else None,
    )
    async with TaiyiAgent(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ["TAIYIFLOW_FLOW_ID"],
        enable_builtin_tools=False,
    ) as agent:
        names = await client.register_tools(
            os.environ.get("TAIYIFLOW_MCP_NAME", "mcp"), agent.plugins
        )
        print("已注册的 MCP 工具：", ", ".join(names) or "无")

        session = agent.session()
        async for event in session.chat(os.environ.get("TAIYIFLOW_MCP_PROMPT", "你好")):
            if event.message_text is not None:
                print(event.message_text, end="", flush=True)
        print()


if __name__ == "__main__":
    asyncio.run(main())
