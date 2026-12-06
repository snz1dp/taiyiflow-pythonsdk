import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from taiyiagent.models import ChatRequest, ToolCall
from taiyiagent.plugins import PluginManager, TodoPlugin
from taiyiagent.plugins.manager import ToolExecutionContext
from taiyiagent.plugins.media import MediaUnderstandingPlugin
from taiyiagent.plugins.runtime import (
    AskUserPlugin,
    ScheduleRoute,
    ScheduleTools,
    SessionContextPlugin,
    UserInteractionRequest,
    UserInteractionResponse,
)
from taiyiagent.plugins.search import SearchPlugin
from taiyiagent.plugins.shell import ShellPlugin
from taiyiagent.transport.config import FlowMetadata
from taiyiagent.transport.rest import RestClient

BASE = "https://example.test"


def context(tmp_path: Path, **kwargs: Any) -> ToolExecutionContext:
    values: dict[str, Any] = {
        "session_id": "session-1",
        "flow_id": "business-flow",
        "run_id": "run-1",
        "workspace": tmp_path,
    }
    values.update(kwargs)
    return ToolExecutionContext(**values)


def call(tool_name: str, **arguments: Any) -> ToolCall:
    return ToolCall(id="call-1", name=tool_name, arguments=arguments)


def rest_client() -> RestClient:
    return RestClient(BASE, "secret")


@pytest.mark.asyncio
@respx.mock
async def test_image_upload_uses_business_flow_and_understanding_uses_image_flow(
    tmp_path: Path,
) -> None:
    (tmp_path / "image.png").write_bytes(b"image")
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"image_flow_id": "image-flow"})
    )
    upload = respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/image.png"}
        )
    )
    submitted = respx.post(BASE + "/api/v1/run/image-flow").mock(
        return_value=httpx.Response(202, json={"task_id": "flow-task-1", "status": "pending"})
    )
    respx.get(BASE + "/api/v1/run/tasks/flow-task-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "task_id": "flow-task-1",
                "status": "success",
                "session_id": "media-session",
                "result": {"outputs": ["visible text"], "media_type": "text/plain"},
            },
        )
    )
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        result = await plugin.image(
            context(tmp_path), call("image_understanding", path="image.png")
        )
    finally:
        await rest.aclose()
    assert result.success
    assert result.result["text"] == "visible text"
    assert result.result["uploaded_files"][0]["remote_path"] == "remote/image.png"
    # session_id travels as a query parameter, not a form field (Java R4 fix).
    assert upload.calls[0].request.url.params["session_id"] == "session-1"
    assert b'name="session_id"' not in upload.calls[0].request.content
    request_body = json.loads(submitted.calls[0].request.content)
    assert request_body["async"] is True
    assert request_body["files"] == ["remote/image.png"]
    assert request_body["tweaks"]["TextOutput-fXIUJ"] == {"output_format": "text"}


@pytest.mark.asyncio
@respx.mock
async def test_document_run_is_synchronous_and_preserves_parsed_output(tmp_path: Path) -> None:
    (tmp_path / "document.pdf").write_bytes(b"pdf")
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(
            200, json={"doc_unstructured_flow_id": "document-flow", "doc_exts": ["pdf"]}
        )
    )
    respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/document.pdf"}
        )
    )
    run = respx.post(BASE + "/api/v1/run/document-flow").mock(
        return_value=httpx.Response(
            200,
            json={
                "outputs": ['{"items":[{"text":"first"}],"extra":1}'],
                "session_id": "document-session",
            },
        )
    )
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        result = await plugin.document(
            context(tmp_path), call("document_unstructured", path="document.pdf")
        )
    finally:
        await rest.aclose()
    assert result.success
    assert result.result["items"] == [{"text": "first"}]
    assert result.result["parsed_output"]["extra"] == 1
    assert json.loads(run.calls[0].request.content)["async"] is False


@pytest.mark.asyncio
@respx.mock
async def test_unknown_media_submission_is_not_retried_and_keeps_upload_receipt(
    tmp_path: Path,
) -> None:
    (tmp_path / "audio.mp3").write_bytes(b"audio")
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"audio_flow_id": "audio-flow"})
    )
    respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/audio.mp3"}
        )
    )
    submissions = 0

    def fail_submission(request: httpx.Request) -> httpx.Response:
        nonlocal submissions
        submissions += 1
        raise httpx.ConnectError("lost", request=request)

    respx.post(BASE + "/api/v1/run/audio-flow").mock(side_effect=fail_submission)
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        result = await plugin.audio(
            context(tmp_path), call("audio_understanding", path="audio.mp3")
        )
    finally:
        await rest.aclose()
    assert not result.success
    assert result.result["failed_stage"] == "understanding"
    assert result.result["uploaded_files"][0]["remote_path"] == "remote/audio.mp3"
    assert submissions == 1


@pytest.mark.asyncio
@respx.mock
async def test_media_validation_batch_precheck_fails_with_zero_uploads(tmp_path: Path) -> None:
    # Second file invalid (empty): the whole batch must fail before the first
    # valid file is uploaded (Java cee51a3 D-MEDIA-VALIDATION).
    (tmp_path / "good.png").write_bytes(b"image")
    (tmp_path / "empty.png").write_bytes(b"")
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"image_flow_id": "image-flow"})
    )
    upload = respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/good.png"}
        )
    )
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        result = await plugin.image(
            context(tmp_path),
            call("image_understanding", paths=["good.png", "empty.png"]),
        )
    finally:
        await rest.aclose()
    assert not result.success
    assert result.result["failed_stage"] == "validation"
    assert result.result["uploaded_files"] == []
    assert "must not be empty" in result.error
    assert upload.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_media_validation_config_unreachable_is_structured_failure(tmp_path: Path) -> None:
    (tmp_path / "image.png").write_bytes(b"image")

    def fail_config(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable", request=request)

    respx.get(BASE + "/api/v1/config").mock(side_effect=fail_config)
    upload = respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/image.png"}
        )
    )
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        result = await plugin.image(
            context(tmp_path), call("image_understanding", path="image.png")
        )
    finally:
        await rest.aclose()
    assert not result.success
    assert result.result["failed_stage"] == "validation"
    assert result.result["uploaded_files"] == []
    assert upload.call_count == 0


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    ("setup", "match"),
    [
        ("oversized", "exceeds max_file_size_upload"),
        # Workspace-internal symlinks resolve to their real path (same as Java
        # toRealPath); only links escaping the workspace are rejected.
        ("symlink_escape", "escapes the configured workspace"),
        ("directory", "non-symbolic-link"),
        ("bad_extension", "Unsupported image extension"),
        ("count", "count exceeds once_max_file_count"),
    ],
)
async def test_media_validation_matrix_is_structured_with_zero_uploads(
    tmp_path: Path, setup: str, match: str
) -> None:
    config: dict[str, Any] = {"image_flow_id": "image-flow"}
    paths = ["image.png"]
    if setup == "oversized":
        (tmp_path / "image.png").write_bytes(b"x" * (1024 * 1024 + 1))
        config["max_file_size_upload"] = 1
    elif setup == "symlink_escape":
        outside = tmp_path.parent / f"outside-{tmp_path.name}.png"
        outside.write_bytes(b"image")
        (tmp_path / "image.png").symlink_to(outside)
    elif setup == "directory":
        (tmp_path / "image.png").mkdir()
    elif setup == "bad_extension":
        (tmp_path / "image.txt").write_bytes(b"image")
        paths = ["image.txt"]
    elif setup == "count":
        (tmp_path / "image.png").write_bytes(b"image")
        (tmp_path / "second.png").write_bytes(b"image")
        paths = ["image.png", "second.png"]
        config["once_max_file_count"] = 1
    respx.get(BASE + "/api/v1/config").mock(return_value=httpx.Response(200, json=config))
    upload = respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/image.png"}
        )
    )
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        result = await plugin.image(context(tmp_path), call("image_understanding", paths=paths))
    finally:
        await rest.aclose()
    assert not result.success
    assert result.result["failed_stage"] == "validation"
    assert result.result["uploaded_files"] == []
    assert match in result.error
    assert upload.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_document_validation_precheck_is_structured_with_zero_uploads(
    tmp_path: Path,
) -> None:
    (tmp_path / "good.pdf").write_bytes(b"pdf")
    (tmp_path / "empty.pdf").write_bytes(b"")
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(
            200, json={"doc_unstructured_flow_id": "document-flow", "doc_exts": ["pdf"]}
        )
    )
    upload = respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/good.pdf"}
        )
    )
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        result = await plugin.document(
            context(tmp_path),
            call("document_unstructured", paths=["good.pdf", "empty.pdf"]),
        )
    finally:
        await rest.aclose()
    assert not result.success
    assert result.result["failed_stage"] == "validation"
    assert result.result["uploaded_files"] == []
    assert "must not be empty" in result.error
    assert upload.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_document_validation_rejects_unsupported_extension_before_upload(
    tmp_path: Path,
) -> None:
    (tmp_path / "report.xyz").write_bytes(b"data")
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(
            200, json={"doc_unstructured_flow_id": "document-flow", "doc_exts": ["pdf"]}
        )
    )
    upload = respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/report.xyz"}
        )
    )
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        result = await plugin.document(
            context(tmp_path), call("document_unstructured", path="report.xyz")
        )
    finally:
        await rest.aclose()
    assert not result.success
    assert result.result["failed_stage"] == "validation"
    assert "not enabled" in result.error
    assert upload.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_media_upload_stage_failure_keeps_partial_receipt(tmp_path: Path) -> None:
    # Validation passes for both files; the second upload fails at the server.
    # The receipt of the first uploaded file must be preserved (upload stage).
    (tmp_path / "first.png").write_bytes(b"image")
    (tmp_path / "second.png").write_bytes(b"image")
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"image_flow_id": "image-flow"})
    )
    responses = [
        httpx.Response(201, json={"flow_id": "business-flow", "file_path": "remote/first.png"}),
        httpx.Response(500, json={"detail": "upload failed"}),
    ]
    respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(side_effect=responses)
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        result = await plugin.image(
            context(tmp_path),
            call("image_understanding", paths=["first.png", "second.png"]),
        )
    finally:
        await rest.aclose()
    assert not result.success
    assert result.result["failed_stage"] == "upload"
    assert result.result["uploaded_files"][0]["remote_path"] == "remote/first.png"
    assert len(result.result["uploaded_files"]) == 1


@pytest.mark.asyncio
@respx.mock
async def test_screenshot_understanding_adds_coordinate_prompt_and_text_output(
    tmp_path: Path,
) -> None:
    (tmp_path / "screen.png").write_bytes(b"screen")
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"image_flow_id": "image-flow"})
    )
    respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/screen.png"}
        )
    )
    run = respx.post(BASE + "/api/v1/run/image-flow").mock(
        return_value=httpx.Response(202, json={"task_id": "task-1", "status": "pending"})
    )
    respx.get(BASE + "/api/v1/run/tasks/task-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "task_id": "task-1",
                "status": "success",
                "result": {"outputs": ["button at 10,20"]},
            },
        )
    )
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        text = await plugin.understand_screenshot(
            context(tmp_path),
            {
                "path": "screen.png",
                "input": "Where is the button?",
                "screenshot_width_px": 100,
                "screenshot_height_px": 80,
            },
        )
    finally:
        await rest.aclose()
    assert text == "button at 10,20"
    body = json.loads(run.calls[0].request.content)
    assert "截图坐标上下文" in body["input_value"]
    assert "100 x 80" in body["input_value"]
    assert body["tweaks"]["image_compression_strategy"] == "passthrough"


CATALOG = {
    "available_models": [
        {"model_key": "vision-model", "multimodal_supported": True},
        {"model_key": "text-model", "multimodal_supported": False},
    ]
}


def media_context(tmp_path: Path, model: str | None) -> ToolExecutionContext:
    return context(
        tmp_path,
        chat_request=ChatRequest(model=model),
        capabilities={"model": model},
    )


@pytest.mark.asyncio
@respx.mock
async def test_image_understanding_sends_selected_multimodal_model_and_caches_catalog(
    tmp_path: Path,
) -> None:
    (tmp_path / "image.png").write_bytes(b"image")
    config = respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"image_flow_id": "image-flow"})
    )
    catalog = respx.get(BASE + "/api/v1/agents/flows/business-flow/models").mock(
        return_value=httpx.Response(200, json=CATALOG)
    )
    respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/image.png"}
        )
    )
    submissions = respx.post(BASE + "/api/v1/run/image-flow").mock(
        side_effect=[
            httpx.Response(202, json={"task_id": "task-1", "status": "pending"}),
            httpx.Response(202, json={"task_id": "task-2", "status": "pending"}),
        ]
    )
    respx.get(url__regex=r"/api/v1/run/tasks/task-[12]$").mock(
        return_value=httpx.Response(
            200,
            json={
                "task_id": "task-1",
                "status": "success",
                "result": {"outputs": ["visible text"]},
            },
        )
    )
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        # First call: model from the request. Second call: model from capabilities only.
        # The catalog is queried once per flow, not once per call.
        first = await plugin.image(
            media_context(tmp_path, "vision-model"),
            call("image_understanding", path="image.png"),
        )
        second = await plugin.image(
            context(tmp_path, capabilities={"model": "vision-model"}),
            call("image_understanding", path="image.png"),
        )
    finally:
        await rest.aclose()
    assert first.success and second.success
    bodies = [json.loads(item.request.content) for item in submissions.calls]
    assert [body["model"] for body in bodies] == ["vision-model", "vision-model"]
    assert catalog.call_count == 1
    assert config.call_count == 2


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    ("model", "catalog_responses", "catalog_status", "catalog_calls"),
    [
        ("text-model", [httpx.Response(200, json=CATALOG)], 200, 1),
        ("missing-model", [httpx.Response(200, json=CATALOG)], 200, 1),
        # An unavailable catalog falls back to the flow default model and is not cached.
        (
            "vision-model",
            [
                httpx.Response(500, json={"detail": "down"}),
                httpx.Response(200, json=CATALOG),
            ],
            500,
            2,
        ),
    ],
)
async def test_image_understanding_omits_model_unless_catalog_marks_it_multimodal(
    tmp_path: Path,
    model: str,
    catalog_responses: list[httpx.Response],
    catalog_status: int,
    catalog_calls: int,
) -> None:
    (tmp_path / "image.png").write_bytes(b"image")
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"image_flow_id": "image-flow"})
    )
    catalog = respx.get(BASE + "/api/v1/agents/flows/business-flow/models").mock(
        side_effect=catalog_responses
    )
    respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/image.png"}
        )
    )
    submissions = respx.post(BASE + "/api/v1/run/image-flow").mock(
        side_effect=[
            httpx.Response(202, json={"task_id": "task-1", "status": "pending"}),
            httpx.Response(202, json={"task_id": "task-2", "status": "pending"}),
        ]
    )
    respx.get(url__regex=r"/api/v1/run/tasks/task-[12]$").mock(
        return_value=httpx.Response(
            200,
            json={
                "task_id": "task-1",
                "status": "success",
                "result": {"outputs": ["visible text"]},
            },
        )
    )
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        # Call 1 (no model sent). Call 2 re-queries the catalog only when call 1 failed;
        # on success the cached catalog still says the model is not multimodal.
        results = [
            await plugin.image(
                media_context(tmp_path, model),
                call("image_understanding", path="image.png"),
            )
            for _ in range(2)
        ]
    finally:
        await rest.aclose()
    assert all(result.success for result in results)
    assert "model" not in json.loads(submissions.calls[0].request.content)
    assert catalog.call_count == catalog_calls
    assert catalog.calls[0].response.status_code == catalog_status


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    "code",
    [
        "model_key_not_allowed",
        "model_not_found",
        "provider_unavailable",
        "api_key_invalid",
        "api_key_decrypt_failed",
    ],
)
async def test_rejected_image_model_resubmits_once_without_model_at_submission(
    tmp_path: Path, code: str
) -> None:
    (tmp_path / "image.png").write_bytes(b"image")
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"image_flow_id": "image-flow"})
    )
    respx.get(BASE + "/api/v1/agents/flows/business-flow/models").mock(
        return_value=httpx.Response(200, json=CATALOG)
    )
    upload = respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/image.png"}
        )
    )
    submissions = respx.post(BASE + "/api/v1/run/image-flow").mock(
        side_effect=[
            httpx.Response(
                403,
                json={"detail": "model refused"},
                headers={"X-TaiyiFlow-Error-Code": code},
            ),
            httpx.Response(202, json={"task_id": "task-2", "status": "pending"}),
        ]
    )
    respx.get(BASE + "/api/v1/run/tasks/task-2").mock(
        return_value=httpx.Response(
            200,
            json={
                "task_id": "task-2",
                "status": "success",
                "result": {"outputs": ["fallback text"]},
            },
        )
    )
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        result = await plugin.image(
            media_context(tmp_path, "vision-model"),
            call("image_understanding", path="image.png"),
        )
    finally:
        await rest.aclose()
    assert result.success, result.error
    assert result.result["text"] == "fallback text"
    bodies = [json.loads(item.request.content) for item in submissions.calls]
    assert len(bodies) == 2
    assert bodies[0]["model"] == "vision-model"
    assert "model" not in bodies[1]
    assert upload.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_rejected_image_model_resubmits_once_without_model_on_task_failure(
    tmp_path: Path,
) -> None:
    (tmp_path / "image.png").write_bytes(b"image")
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"image_flow_id": "image-flow"})
    )
    respx.get(BASE + "/api/v1/agents/flows/business-flow/models").mock(
        return_value=httpx.Response(200, json=CATALOG)
    )
    respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/image.png"}
        )
    )
    submissions = respx.post(BASE + "/api/v1/run/image-flow").mock(
        side_effect=[
            httpx.Response(202, json={"task_id": "task-1", "status": "pending"}),
            httpx.Response(202, json={"task_id": "task-2", "status": "pending"}),
        ]
    )
    rejected = httpx.Response(
        200,
        json={
            "task_id": "task-1",
            "status": "failed",
            "error": {"code": "model_key_not_allowed", "message": "not in scope"},
        },
    )
    respx.get(BASE + "/api/v1/run/tasks/task-1").mock(return_value=rejected)
    respx.get(BASE + "/api/v1/run/tasks/task-2").mock(
        return_value=httpx.Response(
            200,
            json={
                "task_id": "task-2",
                "status": "success",
                "result": {"outputs": ["fallback text"]},
            },
        )
    )
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        result = await plugin.image(
            media_context(tmp_path, "vision-model"),
            call("image_understanding", path="image.png"),
        )
    finally:
        await rest.aclose()
    assert result.success, result.error
    assert result.result["text"] == "fallback text"
    assert len(submissions.calls) == 2
    assert "model" not in json.loads(submissions.calls[1].request.content)


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    ("rejection", "expected_submissions"),
    [
        # Bounded: the fallback submission failing the same way is surfaced, not retried.
        (
            httpx.Response(
                403,
                json={"detail": "refused"},
                headers={"X-TaiyiFlow-Error-Code": "model_key_not_allowed"},
            ),
            2,
        ),
        # Other refusals are not model rejections.
        (httpx.Response(403, json={"detail": "no permission"}), 1),
        (httpx.Response(500, json={"detail": "boom"}), 1),
    ],
)
async def test_image_model_fallback_is_bounded_and_skips_other_errors(
    tmp_path: Path, rejection: httpx.Response, expected_submissions: int
) -> None:
    (tmp_path / "image.png").write_bytes(b"image")
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"image_flow_id": "image-flow"})
    )
    respx.get(BASE + "/api/v1/agents/flows/business-flow/models").mock(
        return_value=httpx.Response(200, json=CATALOG)
    )
    respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/image.png"}
        )
    )
    rejection_with_code = httpx.Response(
        403, json={"detail": "refused"}, headers={"X-TaiyiFlow-Error-Code": "model_key_not_allowed"}
    )
    submissions = respx.post(BASE + "/api/v1/run/image-flow").mock(
        side_effect=[rejection, rejection_with_code]
    )
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        result = await plugin.image(
            media_context(tmp_path, "vision-model"),
            call("image_understanding", path="image.png"),
        )
    finally:
        await rest.aclose()
    assert not result.success
    assert result.result["failed_stage"] == "understanding"
    assert result.result["uploaded_files"][0]["remote_path"] == "remote/image.png"
    assert submissions.call_count == expected_submissions


@pytest.mark.asyncio
@respx.mock
async def test_task_failure_with_other_code_is_not_retried(tmp_path: Path) -> None:
    (tmp_path / "image.png").write_bytes(b"image")
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"image_flow_id": "image-flow"})
    )
    respx.get(BASE + "/api/v1/agents/flows/business-flow/models").mock(
        return_value=httpx.Response(200, json=CATALOG)
    )
    respx.post(BASE + "/api/v1/agents/upload/business-flow").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/image.png"}
        )
    )
    submissions = respx.post(BASE + "/api/v1/run/image-flow").mock(
        return_value=httpx.Response(202, json={"task_id": "task-1", "status": "pending"})
    )
    respx.get(BASE + "/api/v1/run/tasks/task-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "task_id": "task-1",
                "status": "failed",
                "error": {"code": "provider_timeout", "message": "slow"},
            },
        )
    )
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        result = await plugin.image(
            media_context(tmp_path, "vision-model"),
            call("image_understanding", path="image.png"),
        )
    finally:
        await rest.aclose()
    assert not result.success
    assert "provider_timeout" in result.error
    assert submissions.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_screenshot_understanding_sends_multimodal_model_and_audio_does_not(
    tmp_path: Path,
) -> None:
    (tmp_path / "screen.png").write_bytes(b"screen")
    (tmp_path / "audio.mp3").write_bytes(b"audio")
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(
            200, json={"image_flow_id": "image-flow", "audio_flow_id": "audio-flow"}
        )
    )
    respx.get(BASE + "/api/v1/agents/flows/business-flow/models").mock(
        return_value=httpx.Response(200, json=CATALOG)
    )
    respx.post(url__regex=r"/api/v1/agents/upload/business-flow\?").mock(
        return_value=httpx.Response(
            201, json={"flow_id": "business-flow", "file_path": "remote/file"}
        )
    )
    image_run = respx.post(BASE + "/api/v1/run/image-flow").mock(
        return_value=httpx.Response(202, json={"task_id": "image-task", "status": "pending"})
    )
    audio_run = respx.post(BASE + "/api/v1/run/audio-flow").mock(
        return_value=httpx.Response(202, json={"task_id": "audio-task", "status": "pending"})
    )
    respx.get(url__regex=r"/api/v1/run/tasks/(image|audio)-task$").mock(
        return_value=httpx.Response(
            200,
            json={
                "task_id": "image-task",
                "status": "success",
                "result": {"outputs": ["seen"]},
            },
        )
    )
    rest = rest_client()
    plugin = MediaUnderstandingPlugin(rest)
    try:
        text = await plugin.understand_screenshot(
            media_context(tmp_path, "vision-model"), {"path": "screen.png", "input": "What?"}
        )
        audio = await plugin.audio(
            media_context(tmp_path, "vision-model"),
            call("audio_understanding", path="audio.mp3"),
        )
    finally:
        await rest.aclose()
    assert text == "seen"
    assert audio.success
    assert json.loads(image_run.calls[0].request.content)["model"] == "vision-model"
    assert "model" not in json.loads(audio_run.calls[0].request.content)


@pytest.mark.asyncio
@respx.mock
async def test_schedule_tools_use_trusted_flow_and_validate_payload(tmp_path: Path) -> None:
    create = respx.post(BASE + "/api/v1/agents/client/schedules").mock(
        return_value=httpx.Response(200, json={"id": "schedule-1"})
    )
    rest = rest_client()
    tools = ScheduleTools(rest, ScheduleRoute("cli", "client-1", "device-1"))
    try:
        invalid = await tools.create(
            context(tmp_path),
            call("schedule_create", name="bad", schedule_type="interval", prompt="x"),
        )
        result = await tools.create(
            context(tmp_path),
            call(
                "schedule_create",
                name="nightly",
                schedule_type="cron",
                cron_expr="0 0 * * *",
                prompt="run",
                flow_id="untrusted-flow",
            ),
        )
    finally:
        await rest.aclose()
    assert not invalid.success
    assert result.success
    payload = json.loads(create.calls[0].request.content)
    assert payload["flow_id"] == "business-flow"
    assert "untrusted-flow" not in payload.values()


@pytest.mark.asyncio
async def test_todo_is_bounded_transient_and_cleared_per_session(tmp_path: Path) -> None:
    plugin = TodoPlugin()
    result = await plugin.write(
        context(tmp_path),
        call("todo_write", items=[{"title": " first ", "status": "in_progress"}]),
    )
    assert result.success
    assert result.result["transient"] is True
    assert result.result["items"][0]["title"] == "first"
    plugin.close_session("session-1")
    assert plugin._sessions == {}
    invalid = await plugin.write(
        context(tmp_path), call("todo_write", items=[{"title": "x", "status": "done"}])
    )
    assert not invalid.success


@pytest.mark.asyncio
async def test_ask_user_validates_response_and_observes_cancellation(tmp_path: Path) -> None:
    class Handler:
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def ask(
            self, request: UserInteractionRequest, cancellation_requested: Callable[[], bool]
        ) -> UserInteractionResponse:
            self.started.set()
            if request.questions[0].id == "wait":
                await asyncio.Future()
            return UserInteractionResponse({"choice": ("a", "b")})

    handler = Handler()
    plugin = AskUserPlugin(handler)
    result = await plugin.ask(
        context(tmp_path),
        call("ask_user", questions=[{"id": "choice", "prompt": "Choose"}]),
    )
    assert result.success
    assert result.result["answers"] == {"choice": ["a", "b"]}

    cancelled = False
    waiting = asyncio.create_task(
        plugin.ask(
            context(tmp_path, cancellation_requested=lambda: cancelled),
            call("ask_user", questions=[{"id": "wait", "prompt": "Wait"}]),
        )
    )
    await handler.started.wait()
    cancelled = True
    cancelled_result = await waiting
    assert not cancelled_result.success
    assert "cancelled" in cancelled_result.error.lower()


@pytest.mark.asyncio
async def test_session_context_returns_metadata_and_tool_capabilities(tmp_path: Path) -> None:
    async def metadata() -> FlowMetadata:
        return FlowMetadata({"id": "business-flow", "features": ["future"], "unknown": 1})

    plugin = SessionContextPlugin(metadata)
    result = await plugin.read(
        context(
            tmp_path,
            task_id="collaboration-task",
            allowed_tools=frozenset({"read_file"}),
            capabilities={"inherited_skills": ["safe"]},
        ),
        call("session_context"),
    )
    assert result.success
    assert result.result["flow_metadata"]["unknown"] == 1
    assert result.result["allowed_tools"] == ["read_file"]
    assert result.result["capabilities"]["inherited_skills"] == ["safe"]


@pytest.mark.asyncio
async def test_builtin_aliases_and_glob_share_sandbox_handlers(tmp_path: Path) -> None:
    (tmp_path / "one.txt").write_text("needle", encoding="utf-8")
    (tmp_path / "two.bin").write_bytes(b"two")
    manager = PluginManager()
    SearchPlugin.register(manager, tmp_path)
    ShellPlugin.register(manager, tmp_path, ())
    try:
        assert manager.get_definition("glob_files") is not None
        assert manager.get_definition("shell_exec") is not None
        assert manager.get_definition("task_output") is not None
        result = await manager.execute(context(tmp_path), call("glob_files", pattern="*.txt"))
    finally:
        await manager.aclose()
    assert result.success
    assert result.result["files"] == ["one.txt"]
