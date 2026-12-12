"""Credential store, outbox edge cases, REST helpers and worker entry (Phase 15.1c)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from taiyiagent.errors import ApiError, AuthenticationError, ConfigurationError
from taiyiagent.tools.outbox import (
    InMemoryReportOutbox,
    OutboxEntry,
    OutboxLimits,
    OutboxStatus,
    OutboxType,
    canonical_text,
    checkpoint_results_entry,
    client_result_entry,
    entry_id,
    new_submission_id,
    safe_error,
)
from taiyiagent.transport import RestClient
from taiyiagent.transport.rest import (
    LOGIN_PAGE_DETAIL,
    LOGIN_REDIRECT_DETAIL,
    append_query,
    is_login_page,
)
from taiyiagent.worker import EncryptedFileCredentialStore, PersistentCredentials

# ---------------------------------------------------------------------------
# EncryptedFileCredentialStore
# ---------------------------------------------------------------------------


def store_for(tmp_path: Path) -> EncryptedFileCredentialStore:
    return EncryptedFileCredentialStore(tmp_path / "creds.enc", tmp_path / "key.bin")


def test_credential_store_roundtrip_and_permissions(tmp_path: Path) -> None:
    store = store_for(tmp_path)
    assert store.load() is None
    credentials = PersistentCredentials("persistent", "device-1", "access")
    store.save(credentials)
    assert store.load() == credentials
    assert (tmp_path / "creds.enc").stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "key.bin").stat().st_mode & 0o777 == 0o600
    assert "persistent" not in repr(credentials)
    store.clear()
    assert store.load() is None
    store.clear()  # idempotent


def test_credential_store_rejects_workspace_and_same_path(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        EncryptedFileCredentialStore(tmp_path / "a", tmp_path / "a")
    with pytest.raises(ConfigurationError, match="outside"):
        EncryptedFileCredentialStore(
            tmp_path / "ws" / "creds.enc", tmp_path / "key.bin", workspace=tmp_path / "ws"
        )


def test_credential_store_detects_tampering_and_bad_key(tmp_path: Path) -> None:
    store = store_for(tmp_path)
    store.save(PersistentCredentials("p", "d", "a"))
    encrypted = bytearray((tmp_path / "creds.enc").read_bytes())
    encrypted[-1] ^= 0xFF
    (tmp_path / "creds.enc").write_bytes(bytes(encrypted))
    with pytest.raises(AuthenticationError, match="invalid"):
        store.load()
    (tmp_path / "key.bin").write_bytes(b"short-key")
    with pytest.raises(AuthenticationError, match="key is invalid"):
        store.load()


def test_credential_store_rejects_non_object_payload(tmp_path: Path) -> None:
    import secrets

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    store = store_for(tmp_path)
    store.save(PersistentCredentials("p", "d", "a"))
    key = (tmp_path / "key.bin").read_bytes()
    nonce = secrets.token_bytes(12)
    (tmp_path / "creds.enc").write_bytes(nonce + AESGCM(key).encrypt(nonce, b"[1,2]", None))
    with pytest.raises(AuthenticationError, match="invalid"):
        store.load()


# ---------------------------------------------------------------------------
# Outbox edge cases
# ---------------------------------------------------------------------------


def result_payload(call_id: str = "call-1", result: str = "done") -> dict[str, Any]:
    return {
        "flow_id": "flow-1",
        "session_id": "session-1",
        "message_id": "message-1",
        "run_id": "run-1",
        "call_id": call_id,
        "success": True,
        "result": result,
    }


def test_outbox_limits_validation() -> None:
    with pytest.raises(ValueError):
        OutboxLimits(max_entries=0)
    with pytest.raises(ValueError):
        OutboxLimits(max_entry_bytes=100, max_total_bytes=50)


def test_outbox_retry_budget_exhaustion_and_dead_letter() -> None:
    outbox = InMemoryReportOutbox(OutboxLimits(max_retries=2))
    entry = outbox.put(client_result_entry(result_payload()))
    outbox.mark_reporting(entry.id)
    retried = outbox.mark_retry(entry.id, "boom __TOKEN__=secret", backoff=0.0)
    assert retried.status is OutboxStatus.PENDING
    assert retried.retry_count == 1
    # safe_error normalizes to a bounded identifier-safe token, not free text
    assert retried.last_error == "boom___TOKEN___secret"
    exhausted = outbox.mark_retry(entry.id, "again", backoff=0.0)
    assert exhausted.status is OutboxStatus.DEAD_LETTER
    assert exhausted.last_error == "retry-budget-exhausted"
    assert exhausted.is_due is False
    # dead letters are excluded from pending lists and cannot be revived
    assert outbox.list(OutboxType.CLIENT_TOOL_RESULT) == []
    assert outbox.mark_reporting(entry.id).status is OutboxStatus.DEAD_LETTER
    outbox.delete(entry.id)
    assert outbox.find(entry.id) is None
    outbox.delete(entry.id)  # idempotent


def test_outbox_conflict_dead_letters_existing_entry() -> None:
    from taiyiagent.errors import ReportConflictError

    outbox = InMemoryReportOutbox()
    outbox.put(client_result_entry(result_payload(result="first")))
    with pytest.raises(ReportConflictError):
        outbox.put(client_result_entry(result_payload(result="second")))
    entries = outbox.list_all()
    assert entries[0].status is OutboxStatus.DEAD_LETTER
    assert entries[0].last_error == "result-conflict"
    # repeating the conflicting payload keeps raising; the original stays dead-lettered
    with pytest.raises(ReportConflictError):
        outbox.put(client_result_entry(result_payload(result="second")))
    # an identical final result is accepted and returns the stored copy
    fresh = InMemoryReportOutbox()
    fresh.put(client_result_entry(result_payload(result="same")))
    same = fresh.put(client_result_entry(result_payload(result="same")))
    assert same.payload["result"] == "same"


def test_outbox_bounds_and_identity_validation() -> None:
    from taiyiagent.errors import OutboxError

    outbox = InMemoryReportOutbox(OutboxLimits(max_entries=1))
    outbox.put(client_result_entry(result_payload("call-1")))
    with pytest.raises(OutboxError, match="bounds"):
        outbox.put(client_result_entry(result_payload("call-2")))
    big = InMemoryReportOutbox(OutboxLimits(max_entry_bytes=200, max_total_bytes=10_000))
    with pytest.raises(OutboxError, match="max-entry-bytes"):
        big.put(client_result_entry(result_payload(result="x" * 500)))
    forged = client_result_entry(result_payload())
    forged.id = "forged-id"
    with pytest.raises(OutboxError, match="identity"):
        outbox.put(forged)
    with pytest.raises(OutboxError, match="Unknown"):
        outbox.mark_reporting("missing")


def test_checkpoint_entry_hash_and_submission_id() -> None:
    from taiyiagent.errors import OutboxError

    payload = [{"call_id": "call-1", "success": True}]
    submission = new_submission_id("checkpoint-1", payload)
    assert submission == new_submission_id("checkpoint-1", payload)
    entry = checkpoint_results_entry(
        flow_id="flow-1",
        session_id="session-1",
        run_id="run-1",
        checkpoint_id="checkpoint-1",
        checkpoint_version=2,
        submission_id=submission,
        payload=payload,
    )
    outbox = InMemoryReportOutbox()
    stored = outbox.put(entry)
    assert outbox.for_checkpoint("checkpoint-1")[0].id == stored.id
    assert outbox.for_checkpoint("other") == []
    tampered = entry.copy()
    tampered.submission_hash = "0" * 64
    with pytest.raises(OutboxError, match="hash mismatch"):
        outbox.put(tampered)


def test_outbox_helpers() -> None:
    from taiyiagent.errors import OutboxError

    assert safe_error(None) == "report-failed"
    assert safe_error("a b/c") == "a_b_c"
    with pytest.raises(OutboxError):
        canonical_text({"bad": object()})
    with pytest.raises(OutboxError):
        client_result_entry({"call_id": "call-1"})
    assert entry_id(OutboxType.CLIENT_TOOL_RESULT, "k").startswith("client_tool_result-")
    value = {"a": 1}
    restored = OutboxEntry.from_dict(
        client_result_entry(result_payload()).to_dict() | {"payload": value}
    )
    assert restored.type is OutboxType.CLIENT_TOOL_RESULT


def test_file_outbox_quarantines_oversized_and_identity_mismatch(tmp_path: Path) -> None:
    from taiyiagent.tools.outbox import FileReportOutbox

    outbox = FileReportOutbox(tmp_path)
    entry = outbox.put(client_result_entry(result_payload()))
    # oversized record on disk (relative to the tighter reload limits)
    (outbox.directory / "big.json").write_text("{" + "x" * 900 + "}", encoding="utf-8")
    # identity mismatch: valid entry stored under wrong filename
    other = client_result_entry(result_payload("call-9"))
    (outbox.directory / "wrong-name.json").write_text(
        canonical_text(other.to_dict()), encoding="utf-8"
    )
    recovered = FileReportOutbox(
        tmp_path, OutboxLimits(max_entry_bytes=800, max_total_bytes=100_000)
    )
    assert recovered.find(entry.id) is not None
    quarantined = list(recovered.quarantine_directory.iterdir())
    reasons = {path.name.split(".json.")[1].split("-")[0] for path in quarantined}
    assert "oversized" in reasons
    assert "identity" in reasons


# ---------------------------------------------------------------------------
# RestClient helpers
# ---------------------------------------------------------------------------


def test_append_query_sorts_and_skips_none() -> None:
    assert append_query("/p", {}) == "/p"
    assert append_query("/p", {"b": 2, "a": 1, "c": None}) == "/p?a=1&b=2"
    assert append_query("/p?x=1", {"a": 1}) == "/p?x=1&a=1"
    assert append_query("/p", {"a": [1, None, 2]}) == "/p?a=1&a=2"


@respx.mock
async def test_rest_multipart_streaming_content_factory() -> None:
    route = respx.post("https://api.test/upload").mock(return_value=httpx.Response(200, json={}))

    async def chunks() -> Any:
        yield b"part-1"
        yield b"part-2"

    client = RestClient("https://api.test", api_key="key")
    try:
        await client.post_multipart(
            "/upload",
            fields={"name": "demo"},
            field_name="package_file",
            filename="demo.zip",
            content=chunks,
            content_type="application/zip",
        )
    finally:
        await client.aclose()
    body = route.calls[0].request.content
    assert b"part-1part-2" in body
    assert b'name="name"' in body
    assert b'filename="demo.zip"' in body
    assert route.calls[0].request.headers["content-type"].startswith("multipart/form-data")


@respx.mock
async def test_rest_anonymous_and_raw_helpers() -> None:
    route = respx.get("https://api.test/config").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    client = RestClient("https://api.test", api_key="key")
    try:
        value = await client.get_anonymous("/config")
        assert value == {"ok": True}
        assert "Authorization" not in route.calls[0].request.headers
        raw = await client.get_raw("/config", raise_for_status=False)
        assert raw.status_code == 200
        assert route.calls[1].request.headers["Authorization"] == "Bearer key"
        empty = respx.post("https://api.test/empty").mock(return_value=httpx.Response(204))
        assert await client.post("/empty", {}) == {}
        assert empty.called
    finally:
        await client.aclose()


@respx.mock
async def test_rest_stream_error_detail_and_unauthorized_retry() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(401, json={"detail": "expired"})
        return httpx.Response(200, text="data: hi\n\n")

    respx.get("https://api.test/stream").mock(side_effect=handler)
    refreshed = {"n": 0}

    async def refresh() -> None:
        refreshed["n"] += 1

    client = RestClient("https://api.test", api_key="key", on_unauthorized=refresh)
    try:
        async with client.stream("GET", "/stream") as response:
            assert response.status_code == 200
        assert refreshed["n"] == 1
    finally:
        await client.aclose()

    respx.get("https://api.test/bad").mock(
        return_value=httpx.Response(500, json={"detail": "server exploded"})
    )
    client = RestClient("https://api.test", api_key="key")
    try:
        with pytest.raises(ApiError) as excinfo:
            async with client.stream("GET", "/bad"):
                pass
        assert excinfo.value.status_code == 500
        assert excinfo.value.detail == "server exploded"
    finally:
        await client.aclose()


ABNORMAL_2XX = [
    pytest.param(httpx.Response(200, text="<html></html>"), id="html-without-content-type"),
    pytest.param(
        httpx.Response(200, text="<html></html>", headers={"Content-Type": "text/html"}), id="html"
    ),
    pytest.param(
        httpx.Response(200, text="ok", headers={"Content-Type": "text/plain"}), id="plain"
    ),
    pytest.param(
        httpx.Response(200, text='{"broken"', headers={"Content-Type": "application/json"}),
        id="broken-json",
    ),
    pytest.param(httpx.Response(200, json="ok"), id="scalar-json"),
]


@pytest.mark.parametrize("response", ABNORMAL_2XX)
@respx.mock
async def test_rest_non_json_2xx_is_a_credential_failure(response: httpx.Response) -> None:
    route = respx.get("https://api.test/thing").mock(return_value=response)
    client = RestClient("https://api.test", api_key="key")
    try:
        with pytest.raises(ApiError) as excinfo:
            await client.get("/thing")
        assert excinfo.value.status_code == 401
        assert excinfo.value.detail == {"detail": LOGIN_PAGE_DETAIL}
        assert route.call_count == 1
    finally:
        await client.aclose()


@pytest.mark.parametrize("response", ABNORMAL_2XX)
@respx.mock
async def test_rest_non_json_2xx_refreshes_credentials_once_and_retries(
    response: httpx.Response,
) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return response if calls["n"] == 1 else httpx.Response(200, json={"ok": True})

    respx.get("https://api.test/thing").mock(side_effect=handler)
    refreshed = {"n": 0}

    async def refresh() -> None:
        refreshed["n"] += 1

    client = RestClient("https://api.test", api_key="key", on_unauthorized=refresh)
    try:
        assert await client.get("/thing") == {"ok": True}
        assert refreshed["n"] == 1 and calls["n"] == 2
    finally:
        await client.aclose()


LOGIN_PAGE = "<html><body>系统登录 token-secret</body></html>"


def test_login_page_matrix() -> None:
    assert is_login_page(
        httpx.Response(200, text=LOGIN_PAGE, headers={"Content-type": "Text/HTML; charset=UTF-8"})
    )
    assert is_login_page(httpx.Response(200, text=LOGIN_PAGE))
    assert not is_login_page(httpx.Response(200, json={"ok": True}))
    assert not is_login_page(httpx.Response(200, json=["ok"]))
    # An empty body is a no-content result, not a login page.
    assert not is_login_page(httpx.Response(204, headers={"Content-Type": "text/html"}))
    assert not is_login_page(httpx.Response(200, headers={"Content-Type": "text/html"}))
    # A scalar JSON body is not an API payload either (Java isNonJsonSuccess).
    assert is_login_page(httpx.Response(200, json="ok"))
    # Only a redirect that targets a login path is a login surface; the
    # backend's own 307 slash normalisation and a missing Location are not.
    for status in (301, 302, 303, 307, 308):
        assert is_login_page(httpx.Response(status, headers={"Location": "/login/index.html"}))
        assert is_login_page(
            httpx.Response(status, headers={"Location": "/sso/Auth?service=x"}),
            base_url="https://api.test/root",
            login_path_patterns=["/sso/auth"],
        )
        assert not is_login_page(httpx.Response(status))
        assert not is_login_page(httpx.Response(status, headers={"Location": "/api/v1/x/"}))
    assert not is_login_page(httpx.Response(302, headers={"Location": "http://[bad"}))
    # Declared patterns replace the default; blank entries are dropped.
    assert not is_login_page(
        httpx.Response(302, headers={"Location": "/login"}),
        login_path_patterns=[" ", "/sso"],
    )
    assert is_login_page(
        httpx.Response(302, headers={"Location": "/login"}),
        login_path_patterns=[" "],
    )
    # Outside JSON calls only the login redirect is abnormal: HTML may be the product.
    assert not is_login_page(
        httpx.Response(200, text=LOGIN_PAGE, headers={"Content-Type": "text/html"}),
        json_expected=False,
    )
    for status in (401, 503):
        assert not is_login_page(
            httpx.Response(status, text=LOGIN_PAGE, headers={"Content-Type": "text/html"})
        )


@respx.mock
async def test_rest_redirect_refreshes_credentials_once_on_json_raw_and_stream_calls() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] % 2 == 1:
            return httpx.Response(302, headers={"Location": "/taiyi/composer/login"})
        return httpx.Response(200, json={"ok": True})

    respx.get("https://api.test/thing").mock(side_effect=handler)
    refreshed = {"n": 0}

    async def refresh() -> None:
        refreshed["n"] += 1

    client = RestClient("https://api.test", api_key="key", on_unauthorized=refresh)
    try:
        assert await client.get("/thing") == {"ok": True}
        assert await client.get_bytes("/thing") == b'{"ok":true}'
        async with client.stream("GET", "/thing") as response:
            assert response.status_code == 200
        assert refreshed["n"] == 3 and calls["n"] == 6
    finally:
        await client.aclose()


@respx.mock
async def test_rest_non_login_redirect_keeps_the_raw_status() -> None:
    # Java XD-B2: the backend's 307 slash normalisation is not a login
    # surface; it neither turns into a 401 nor triggers a credential refresh.
    route = respx.get("https://api.test/thing").mock(
        return_value=httpx.Response(307, headers={"Location": "https://api.test/thing/"})
    )
    refreshed = {"n": 0}

    async def refresh() -> None:
        refreshed["n"] += 1

    client = RestClient("https://api.test", api_key="key", on_unauthorized=refresh)
    try:
        with pytest.raises(ApiError) as excinfo:
            await client.get("/thing")
        assert excinfo.value.status_code == 307
        raw = await client.get_raw("/thing", raise_for_status=False)
        assert raw.status_code == 307
        with pytest.raises(ApiError) as excinfo:
            await client.get_bytes("/thing")
        assert excinfo.value.status_code == 307
        assert refreshed["n"] == 0
        assert route.call_count == 3
    finally:
        await client.aclose()


@respx.mock
async def test_rest_download_login_redirect_refreshes_once() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                302, headers={"Location": "/taiyi/composer/login?token=secret-value"}
            )
        return httpx.Response(200, content=b"<html>product</html>")

    respx.get("https://api.test/files/a").mock(side_effect=handler)
    refreshed = {"n": 0}

    async def refresh() -> None:
        refreshed["n"] += 1

    client = RestClient("https://api.test", api_key="key", on_unauthorized=refresh)
    try:
        # An HTML download that is not a redirect to the login page is the product.
        assert await client.get_bytes("/files/a") == b"<html>product</html>"
        assert refreshed["n"] == 1 and calls["n"] == 2
    finally:
        await client.aclose()


@respx.mock
async def test_rest_login_path_patterns_are_configurable() -> None:
    respx.get("https://api.test/thing").mock(
        return_value=httpx.Response(302, headers={"Location": "/sso/Auth?service=x"})
    )
    configured = RestClient("https://api.test", api_key="key", login_path_patterns=["/SSO/auth "])
    try:
        with pytest.raises(ApiError) as excinfo:
            await configured.get("/thing")
        assert excinfo.value.status_code == 401
        assert excinfo.value.detail == {"detail": LOGIN_REDIRECT_DETAIL}
    finally:
        await configured.aclose()
    default = RestClient("https://api.test", api_key="key")
    try:
        with pytest.raises(ApiError) as excinfo:
            await default.get("/thing")
        assert excinfo.value.status_code == 302
    finally:
        await default.aclose()


@respx.mock
async def test_rest_redirect_without_refresh_is_a_sanitized_401() -> None:
    route = respx.get("https://api.test/thing").mock(
        return_value=httpx.Response(302, headers={"Location": "/taiyi/composer/login?token-secret"})
    )
    client = RestClient("https://api.test", api_key="key")
    try:
        with pytest.raises(ApiError) as excinfo:
            await client.get_bytes("/thing")
        assert excinfo.value.status_code == 401
        assert excinfo.value.detail == {"detail": LOGIN_REDIRECT_DETAIL}
        assert "token-secret" not in str(excinfo.value)
        assert route.call_count == 1
    finally:
        await client.aclose()


@respx.mock
async def test_rest_login_page_refreshes_credentials_once_and_retries() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                200, text=LOGIN_PAGE, headers={"Content-Type": "text/html;charset=UTF-8"}
            )
        return httpx.Response(200, json={"ok": True})

    route = respx.post("https://api.test/api/v1/thing").mock(side_effect=handler)
    refreshed = {"n": 0}

    async def refresh() -> None:
        refreshed["n"] += 1

    client = RestClient("https://api.test", api_key="key", on_unauthorized=refresh)
    try:
        assert await client.post("/api/v1/thing", {"a": 1}) == {"ok": True}
        assert refreshed["n"] == 1 and calls["n"] == 2 and route.calls[0].request.content
    finally:
        await client.aclose()


@respx.mock
async def test_rest_login_page_without_refresh_is_a_sanitized_401() -> None:
    route = respx.get("https://api.test/api/v1/thing").mock(
        return_value=httpx.Response(200, text=LOGIN_PAGE, headers={"Content-Type": "text/html"})
    )
    client = RestClient("https://api.test", api_key="key")
    try:
        with pytest.raises(ApiError) as excinfo:
            await client.get("/api/v1/thing")
        assert excinfo.value.status_code == 401
        assert excinfo.value.detail == {"detail": LOGIN_PAGE_DETAIL}
        assert excinfo.value.path == "/api/v1/thing"
        # The page content and the bearer token never leak into the error.
        assert "token-secret" not in str(excinfo.value) and "key" not in str(excinfo.value)
        assert route.call_count == 1
    finally:
        await client.aclose()


@respx.mock
async def test_rest_login_page_persisting_after_refresh_is_a_401() -> None:
    route = respx.get("https://api.test/api/v1/thing").mock(
        return_value=httpx.Response(200, text=LOGIN_PAGE, headers={"Content-Type": "text/html"})
    )
    refreshed = {"n": 0}

    async def refresh() -> None:
        refreshed["n"] += 1

    client = RestClient("https://api.test", api_key="key", on_unauthorized=refresh)
    try:
        with pytest.raises(ApiError) as excinfo:
            await client.get("/api/v1/thing")
        assert excinfo.value.status_code == 401
        assert refreshed["n"] == 1 and route.call_count == 2
    finally:
        await client.aclose()


@respx.mock
async def test_rest_anonymous_probe_login_page_is_401_without_refresh() -> None:
    route = respx.get("https://api.test/api/v1/public").mock(
        return_value=httpx.Response(200, text=LOGIN_PAGE, headers={"Content-Type": "text/html"})
    )
    refreshed = {"n": 0}

    async def refresh() -> None:
        refreshed["n"] += 1

    client = RestClient("https://api.test", api_key="key", on_unauthorized=refresh)
    try:
        with pytest.raises(ApiError) as excinfo:
            await client.get_anonymous("/api/v1/public")
        assert excinfo.value.status_code == 401
        assert refreshed["n"] == 0 and route.call_count == 1
        assert "Authorization" not in route.calls[0].request.headers
    finally:
        await client.aclose()


@respx.mock
async def test_rest_html_error_status_and_raw_downloads_are_unchanged() -> None:
    respx.get("https://api.test/maintenance").mock(
        return_value=httpx.Response(503, text=LOGIN_PAGE, headers={"Content-Type": "text/html"})
    )
    respx.get("https://api.test/report.html").mock(
        return_value=httpx.Response(200, text=LOGIN_PAGE, headers={"Content-Type": "text/html"})
    )
    client = RestClient("https://api.test", api_key="key")
    try:
        with pytest.raises(ApiError) as excinfo:
            await client.get("/maintenance")
        assert excinfo.value.status_code == 503
        assert await client.get_bytes("/report.html") == LOGIN_PAGE.encode()
        async with client.stream("GET", "/report.html") as response:
            assert response.status_code == 200
    finally:
        await client.aclose()


def test_rest_constructor_validation() -> None:
    with pytest.raises(ConfigurationError):
        RestClient(" ")
    with pytest.raises(ConfigurationError):
        RestClient("https://api.test")
    with pytest.raises(ConfigurationError):
        RestClient("https://api.test", api_key="key", timeout=0)


# ---------------------------------------------------------------------------
# worker_entry console script
# ---------------------------------------------------------------------------


def test_worker_entry_delegates_to_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    import taiyiagent.worker.cli as cli
    from taiyiagent import worker_entry

    seen: list[Any] = []

    def fake_main(argv: Any = None) -> int:
        seen.append(argv)
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    assert worker_entry.main(["--help"]) == 0
    assert seen == [["--help"]]


def test_worker_entry_reports_missing_extra(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import builtins

    from taiyiagent import worker_entry

    real_import = builtins.__import__

    def guarded_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "taiyiagent.worker.cli":
            raise ModuleNotFoundError("No module named 'cryptography'", name="cryptography")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    assert worker_entry.main([]) == 2
    assert "worker extra" in capsys.readouterr().err


def test_worker_entry_reraises_unrelated_import_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    from taiyiagent import worker_entry

    real_import = builtins.__import__

    def guarded_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "taiyiagent.worker.cli":
            raise ModuleNotFoundError("No module named 'other'", name="other")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    with pytest.raises(ModuleNotFoundError):
        worker_entry.main([])
