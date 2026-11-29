"""Q13 (plan 14.3, option B) targeted hardening tests.

Batch 1: M3 redaction coverage + persistent-token exchange exception chains,
L5 RedactingFormatter. Later batches append M4 / L1 / L6 cases here.
"""

from __future__ import annotations

import logging
import os
import traceback
from pathlib import Path

import httpx
import pytest
import respx

from taiyiagent import RedactingFormatter
from taiyiagent.errors import AuthenticationError, TaiyiFlowError, redact
from taiyiagent.worker import PersistentCredentials, WorkerAuth


class MemoryCredentialStore:
    def __init__(self) -> None:
        self.credentials: PersistentCredentials | None = None

    def load(self) -> PersistentCredentials | None:
        return self.credentials

    def save(self, credentials: PersistentCredentials) -> None:
        self.credentials = credentials

    def clear(self) -> None:
        self.credentials = None


# ---------------------------------------------------------------------------
# M3: redact() coverage
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("GET /xeai/sso/salt?persistent_token=pt-secret&x=1", "pt-secret"),
        ("persistent_token=pt-secret", "pt-secret"),
        ("persistent-token: pt-secret", "pt-secret"),
        ("?access_token=at-secret&flow_id=f1", "at-secret"),
        ("access-token=at-secret", "at-secret"),
        ('body {"api_key": "ak-secret", "flow_id": "f1"}', "ak-secret"),
        ('{"access_token": "at-secret"}', "at-secret"),
        ('{"persistent_token":"pt-secret"}', "pt-secret"),
        ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        ("authorization=basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        ("https://user:pass-secret@example.test/path", "pass-secret"),
        ("wss://tok-secret@browser.example/ws", "tok-secret"),
        # pre-existing coverage must keep working
        ("ws://host/path?__TOKEN__=tok-secret", "tok-secret"),
        ("Authorization: Bearer abc123", "abc123"),
        ("api_key=ak-secret", "ak-secret"),
        ("api-key: ak-secret", "ak-secret"),
    ],
)
def test_redact_covers_extended_secret_forms(text: str, secret: str) -> None:
    result = redact(text)
    assert secret not in result
    assert "***" in result


def test_redact_preserves_non_secret_structure() -> None:
    text = 'GET /api?flow_id=f1&session_id=s1 {"code": 0, "detail": "ok"}'
    assert redact(text) == text


def test_redact_json_keeps_closing_quote() -> None:
    result = redact('{"api_key": "ak-secret", "flow_id": "f1"}')
    assert '"***"' in result
    assert '"flow_id": "f1"' in result


def test_redact_url_userinfo_keeps_host_and_path() -> None:
    result = redact("https://user:pass@example.test/xeai/sso?x=1")
    assert result == "https://***@example.test/xeai/sso?x=1"


def test_error_constructor_redacts_extended_forms() -> None:
    err = TaiyiFlowError("failed https://u:p@example.test?persistent_token=pt-secret")
    assert "pt-secret" not in str(err)
    assert "p@example" not in str(err)


# ---------------------------------------------------------------------------
# M3: persistent-token exchange never chains raw httpx exceptions
# ---------------------------------------------------------------------------


def _assert_no_token_leak(err: BaseException, secret: str) -> None:
    rendered = "".join(traceback.format_exception(type(err), err, err.__traceback__))
    assert secret not in rendered
    assert err.__cause__ is None
    assert err.__suppress_context__ is True


@pytest.mark.asyncio
@respx.mock
async def test_exchange_http_error_does_not_chain_url_with_token() -> None:
    respx.get("https://example.test/xeai/sso/salt").mock(
        return_value=httpx.Response(503, json={"message": "unavailable"})
    )
    auth = WorkerAuth.persistent_token("pt-secret", "device-1", MemoryCredentialStore())
    with pytest.raises(AuthenticationError) as caught:
        await auth.authenticate("https://example.test")
    assert "503" in str(caught.value)
    _assert_no_token_leak(caught.value, "pt-secret")
    await auth.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_exchange_rejection_does_not_chain_raw_exception() -> None:
    respx.get("https://example.test/xeai/sso/salt").mock(
        return_value=httpx.Response(401, json={"message": "rejected"})
    )
    store = MemoryCredentialStore()
    auth = WorkerAuth.persistent_token("pt-secret", "device-1", store)
    with pytest.raises(AuthenticationError) as caught:
        await auth.authenticate("https://example.test")
    assert "rejected" in str(caught.value).lower()
    _assert_no_token_leak(caught.value, "pt-secret")
    await auth.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_exchange_transport_failure_does_not_chain_request_url() -> None:
    respx.get("https://example.test/xeai/sso/salt").mock(
        side_effect=httpx.ConnectError("connection refused")
    )
    auth = WorkerAuth.persistent_token("pt-secret", "device-1", MemoryCredentialStore())
    with pytest.raises(AuthenticationError) as caught:
        await auth.authenticate("https://example.test")
    assert "ConnectError" in str(caught.value)
    _assert_no_token_leak(caught.value, "pt-secret")
    await auth.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_exchange_business_rejection_does_not_chain_response() -> None:
    respx.get("https://example.test/xeai/sso/salt").mock(
        return_value=httpx.Response(200, json={"code": 1, "message": "pt-secret"})
    )
    auth = WorkerAuth.persistent_token("pt-secret", "device-1", MemoryCredentialStore())
    with pytest.raises(AuthenticationError) as caught:
        await auth.authenticate("https://example.test")
    _assert_no_token_leak(caught.value, "pt-secret")
    await auth.aclose()


# ---------------------------------------------------------------------------
# L5: RedactingFormatter for plain-text handlers
# ---------------------------------------------------------------------------


def _record_with_exception(message: str) -> logging.LogRecord:
    try:
        raise RuntimeError("request failed ?persistent_token=pt-secret")
    except RuntimeError:
        import sys

        record = logging.LogRecord(
            "taiyiagent.test", logging.ERROR, __file__, 1, message, None, sys.exc_info()
        )
    return record


def test_redacting_formatter_redacts_message_and_traceback() -> None:
    record = _record_with_exception("call failed api_key=ak-secret")
    text = RedactingFormatter().format(record)
    assert "pt-secret" not in text
    assert "ak-secret" not in text
    assert "Traceback" in text
    assert "RuntimeError" in text


def test_redacting_formatter_plain_record_matches_stdlib_when_clean() -> None:
    record = logging.LogRecord(
        "taiyiagent.test", logging.INFO, __file__, 1, "plain message", None, None
    )
    fmt = "%(levelname)s %(name)s %(message)s"
    assert RedactingFormatter(fmt).format(record) == logging.Formatter(fmt).format(record)


def test_redacting_formatter_is_exported_not_auto_installed() -> None:
    import taiyiagent

    assert "RedactingFormatter" in taiyiagent.__all__
    logger = logging.getLogger("taiyiagent")
    assert not any(isinstance(h.formatter, RedactingFormatter) for h in logger.handlers)


# ---------------------------------------------------------------------------
# M4: instruction directories resolve symlinks and enforce containment
# ---------------------------------------------------------------------------


def test_instructions_skip_symlink_file_escaping_directory(tmp_path: Path) -> None:
    from taiyiagent.instructions import load_client_instructions

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("outside secret", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").symlink_to(outside / "secret.md")
    assert load_client_instructions([project]) is None


def test_instructions_allow_symlink_file_inside_directory(tmp_path: Path) -> None:
    from taiyiagent.instructions import load_client_instructions

    project = tmp_path / "project"
    project.mkdir()
    (project / "real.md").write_text("inside content", encoding="utf-8")
    (project / "AGENTS.md").symlink_to(project / "real.md")
    package = load_client_instructions([project])
    assert package is not None
    assert package["layers"][0]["content"] == "inside content"
    assert package["layers"][0]["filePath"] == "AGENTS.md"


def test_instructions_skip_symlink_subdirectory_escape(tmp_path: Path) -> None:
    from taiyiagent.instructions import load_client_instructions

    outside = tmp_path / "outside"
    (outside / ".github").mkdir(parents=True)
    (outside / ".github" / "copilot-instructions.md").write_text(
        "outside copilot", encoding="utf-8"
    )
    project = tmp_path / "project"
    project.mkdir()
    (project / ".github").symlink_to(outside / ".github", target_is_directory=True)
    assert load_client_instructions([project]) is None


def test_instructions_resolve_symlinked_root(tmp_path: Path) -> None:
    from taiyiagent.instructions import load_client_instructions

    real = tmp_path / "real"
    real.mkdir()
    (real / "CLAUDE.md").write_text("root content", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    package = load_client_instructions([link])
    assert package is not None
    assert package["layers"][0]["content"] == "root content"


def test_instructions_skip_unresolvable_root(tmp_path: Path) -> None:
    from taiyiagent.instructions import load_client_instructions

    assert load_client_instructions([tmp_path / "missing"]) is None


# ---------------------------------------------------------------------------
# L1: credential store warns on loose file permissions (never refuses)
# ---------------------------------------------------------------------------


def _credential_store(tmp_path: Path):  # noqa: ANN202 - test helper
    from taiyiagent.worker import EncryptedFileCredentialStore

    return EncryptedFileCredentialStore(
        tmp_path / "creds" / "credentials.enc",
        tmp_path / "creds" / "key.bin",
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits only")
def test_credential_load_warns_on_loose_permissions_but_succeeds(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from taiyiagent.worker import PersistentCredentials

    store = _credential_store(tmp_path)
    store.save(PersistentCredentials("pt", "device", "at"))
    store._credential_file.chmod(0o644)
    store._key_file.chmod(0o644)
    with caplog.at_level(logging.WARNING, logger="taiyiagent"):
        loaded = store.load()
    assert loaded == PersistentCredentials("pt", "device", "at")
    warnings = [r for r in caplog.records if "expected 0600" in r.getMessage()]
    assert len(warnings) == 2
    # the warning must not disclose full paths or secret values
    for record in warnings:
        assert str(tmp_path) not in record.getMessage()
        assert "pt" not in record.getMessage().split()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits only")
def test_credential_load_silent_with_owner_only_permissions(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from taiyiagent.worker import PersistentCredentials

    store = _credential_store(tmp_path)
    store.save(PersistentCredentials("pt", "device", "at"))
    with caplog.at_level(logging.WARNING, logger="taiyiagent"):
        assert store.load() is not None
    assert not [r for r in caplog.records if "expected 0600" in r.getMessage()]


def test_credential_load_missing_file_stays_silent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = _credential_store(tmp_path)
    with caplog.at_level(logging.WARNING, logger="taiyiagent"):
        assert store.load() is None
    assert not caplog.records


# ---------------------------------------------------------------------------
# L6: list_files uses lstat, never follows symlinks for metadata
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_files_reports_symlink_without_target_metadata(tmp_path: Path) -> None:
    from taiyiagent import ToolCall
    from taiyiagent.plugins import FilePlugin

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "regular.txt").write_text("12345", encoding="utf-8")
    (workspace / "subdir").mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("x" * 4096, encoding="utf-8")
    (workspace / "link.txt").symlink_to(outside)
    (workspace / "dirlink").symlink_to(tmp_path, target_is_directory=True)
    (workspace / "broken").symlink_to(tmp_path / "missing")

    plugin = FilePlugin(workspace)
    result = await plugin.list_files(ToolCall(id="1", name="list_files", arguments={}))
    assert result.success
    entries = {item["name"]: item for item in result.result["files"]}
    assert entries["regular.txt"] == {
        "name": "regular.txt",
        "directory": False,
        "size": 5,
    }
    assert entries["subdir"]["directory"] is True
    # symlinks: reported by name, never as their target's dir/size
    for name in ("link.txt", "dirlink", "broken"):
        assert entries[name]["directory"] is False
        assert entries[name]["size"] == 0
