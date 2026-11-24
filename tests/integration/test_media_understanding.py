"""联调 #12：媒体 Flow 的文档/图片理解（计划 7.2）。

前置条件：TAIYIFLOW_BASE_URL、TAIYIFLOW_API_KEY、TAIYIFLOW_FLOW_ID；平台已配置并启用文档流与
图片理解流（/api/v1/config 的 document_flow_id、image_flow_id）；平台允许上传 pdf 与 1x1 png。
单次理解可能较慢，可用 TAIYIFLOW_IT_TIMEOUT（秒）放宽预算。
预期：文件经 FileClient 上传后交给对应媒体 Flow，返回成功结果与理解文本。
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import pytest

from taiyiagent import ToolCall, ToolExecutionContext, ToolResult
from taiyiagent.plugins import MediaUnderstandingPlugin
from tests.integration.conftest import IntegrationSettings
from tests.integration.support import build_agent

pytestmark = pytest.mark.integration

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
DOC_MARKER = "TaiyiFlow"


def _minimal_pdf() -> bytes:
    """生成单页、内容为 DOC_MARKER 的最小合法 PDF（含正确的 xref 偏移）。"""
    stream = f"BT /F1 12 Tf 10 50 Td ({DOC_MARKER} integration note) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 100] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(out)


def _sample_files(workspace: Path) -> dict[str, Path]:
    (workspace / "note.pdf").write_bytes(_minimal_pdf())
    (workspace / "pixel.png").write_bytes(PNG_1X1)
    return {"pdf": workspace / "note.pdf", "png": workspace / "pixel.png"}


def _assert_understood(result: ToolResult, tool_name: str, marker: str | None) -> None:
    assert result.success, f"{tool_name} 失败：{result.error}"
    assert isinstance(result.result, dict)
    text = json.dumps(result.result, ensure_ascii=False)
    assert text.strip("{}[]"), f"{tool_name} 未返回理解结果"
    if marker is not None:
        assert marker in text, f"{tool_name} 结果中未出现文档内容：{text[:200]}"


async def test_document_and_image_understanding(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    files = await asyncio.to_thread(_sample_files, workspace)
    async with build_agent(settings, workspace) as agent:
        context = ToolExecutionContext(
            session_id=agent.session().session_id, flow_id=agent.flow_id, workspace=workspace
        )
        plugin = MediaUnderstandingPlugin(agent.rest)
        try:
            async with asyncio.timeout(time_budget):
                document = await plugin.document(
                    context,
                    ToolCall(
                        id="it-document",
                        name="document_unstructured",
                        arguments={"path": files["pdf"].name, "input": "提取文档中的文字"},
                    ),
                )
            async with asyncio.timeout(time_budget):
                image = await plugin.image(
                    context,
                    ToolCall(
                        id="it-image",
                        name="image_understanding",
                        arguments={"path": files["png"].name, "input": "描述这张图片"},
                    ),
                )
        finally:
            await plugin.aclose()

    _assert_understood(document, "document_unstructured", DOC_MARKER)
    _assert_understood(image, "image_understanding", None)
