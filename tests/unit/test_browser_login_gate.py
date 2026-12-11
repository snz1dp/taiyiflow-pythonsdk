"""27.2 AT-B: read-only browser login-page probe."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from taiyiagent.browser import (
    BrowserMode,
    BrowserRuntime,
    BrowserSettings,
    is_login_gate,
)
from taiyiagent.browser.runtime import LOGIN_GATE_HINT, _Tab
from taiyiagent.models import ToolCall
from taiyiagent.plugins import PluginManager
from taiyiagent.transport import RestClient
from taiyiagent.worker import WorkerConfig

from .test_browser import FakeBrowser, context, runtime

LOGIN = "https://sso.example.com/login"
PAGE = "http://localhost/login"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("", False),
        ("   ", False),
        ("about:blank", False),
        ("file:///tmp/login.html", False),
        ("chrome://settings/signin", False),
        ("https://example.com/home", False),
        ("https://example.com/login", True),
        ("https://example.com/USER/SignIn", True),
        ("https://example.com/logout?next=/", True),
        ("https://example.com/login?ticket=ST-123", False),
        ("https://example.com/login?theme=ticket", True),
        ("https://example.com/login-records", True),
        ("https://[broken", False),
    ],
)
def test_fallback_heuristics_and_the_sso_ticket_exemption(url: str, expected: bool) -> None:
    assert is_login_gate(url) is expected


def test_declared_patterns_win_and_disable_the_fallbacks() -> None:
    patterns = ("/auth/oauth", "#authorize")
    assert is_login_gate("https://example.com/a/auth/oauth2", patterns)
    assert is_login_gate("https://example.com/a#authorize", patterns)
    assert not is_login_gate("https://example.com/login-records", patterns)
    assert not is_login_gate("https://example.com/login", patterns + ("", "  "))
    assert is_login_gate("https://example.com/login", ())


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://sso.example.com/identity/entry", True),
        ("https://sso.example.com/identity/entry/", True),
        ("http://sso.example.com/identity/entry", False),
        ("https://sso.example.com:444/identity/entry", False),
        ("https://sso.example.com/identity/other", False),
        ("https://other.example.com/identity/entry", False),
    ],
)
def test_configured_sso_login_url_matches_origin_and_normalized_path(
    url: str, expected: bool
) -> None:
    sso_login_url = "https://sso.example.com/identity/entry/"
    assert is_login_gate(url, (), sso_login_url) is expected
    # A path that also hits the fallback heuristics is a gate regardless of the SSO setting.
    assert is_login_gate("https://example.com/login", (), "not a url") is True


def test_settings_normalize_login_gate_values() -> None:
    settings = BrowserSettings(
        mode=BrowserMode.HEADLESS,
        login_path_patterns=["/auth"],
        sso_login_url="  /xeai/login ",
    )
    assert settings.login_gate_detection is True
    assert settings.login_path_patterns == ("/auth",)
    assert settings.sso_login_url == "/xeai/login"
    assert BrowserSettings.disabled().sso_login_url is None
    assert BrowserSettings(mode=BrowserMode.HEADLESS, sso_login_url=" ").sso_login_url is None


def tab(url: str) -> _Tab:
    page = SimpleNamespace(url=url)
    return _Tab(session=SimpleNamespace(active_tab=None), id="tab-1", page=page)


@pytest.mark.asyncio
async def test_hit_appends_the_hint_after_the_serialized_result() -> None:
    result = await runtime()._with_login_gate_hint(tab(LOGIN), {"tab_id": "tab-1", "active": True})
    assert isinstance(result, str)
    serialized, hint = result.split("\n\n", 1)
    assert json.loads(serialized) == {"tab_id": "tab-1", "active": True}
    assert hint == LOGIN_GATE_HINT.format(url=LOGIN)
    assert "request_user_action" in hint and "请不要填写或猜测账号" in hint


@pytest.mark.asyncio
async def test_non_ascii_results_are_not_escaped_and_misses_are_unchanged() -> None:
    browser = runtime()
    hit = await browser._with_login_gate_hint(
        tab("https://example.com/login"), {"title": "登录页", "active": True}
    )
    assert isinstance(hit, str)
    assert '{"title":"登录页","active":true}' in hit
    miss = {"tab_id": "tab-1"}
    assert await browser._with_login_gate_hint(tab("https://example.com/home"), miss) is miss


@pytest.mark.asyncio
async def test_detection_switch_and_probe_failures_never_affect_the_result() -> None:
    off = BrowserRuntime(
        BrowserSettings(mode=BrowserMode.HEADLESS, login_gate_detection=False),
        RestClient("http://127.0.0.1:1", "not-used"),
    )
    result = {"tab_id": "tab-1"}
    assert await off._with_login_gate_hint(tab(LOGIN), result) is result

    broken = tab(LOGIN)
    broken.page = SimpleNamespace()  # type: ignore[assignment]
    assert await runtime()._with_login_gate_hint(broken, result) is result


@pytest.mark.asyncio
@respx.mock
async def test_config_sso_login_url_is_read_once_with_a_negative_cache() -> None:
    config = respx.get("https://example.test/api/v1/config").mock(
        side_effect=[
            httpx.ConnectError("down"),
            httpx.Response(200, json={"xeai_sso_login_url": "/xeai/sso/login"}),
        ]
    )
    browser = BrowserRuntime(
        BrowserSettings(mode=BrowserMode.HEADLESS), RestClient("https://example.test", "k")
    )
    try:
        assert await browser._resolved_sso_login_url() is None
        assert await browser._resolved_sso_login_url() is None, "failure is not retried at once"
        assert config.call_count == 1
        browser._config_sso_login_url_retry_at = 0.0
        assert await browser._resolved_sso_login_url() == "https://example.test/xeai/sso/login"
        assert await browser._resolved_sso_login_url() == "https://example.test/xeai/sso/login"
        assert config.call_count == 2

        blank = BrowserRuntime(
            BrowserSettings(mode=BrowserMode.HEADLESS), RestClient("https://example.test", "k")
        )
        respx.get("https://example.test/api/v1/config").mock(
            return_value=httpx.Response(200, json={"default_flow_id": "f"})
        )
        assert await blank._resolved_sso_login_url() is None
        assert blank._config_sso_login_url_resolved is True
    finally:
        await browser.aclose()
        await blank.aclose()


@pytest.mark.asyncio
async def test_explicit_sso_login_url_wins_without_reading_config() -> None:
    calls: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    with respx.mock:
        respx.get("https://example.test/api/v1/config").mock(side_effect=record)
        absolute = BrowserRuntime(
            BrowserSettings(mode=BrowserMode.HEADLESS, sso_login_url="https://sso.example.com/"),
            RestClient("https://example.test", "k"),
        )
        relative = BrowserRuntime(
            BrowserSettings(mode=BrowserMode.HEADLESS, sso_login_url="/sso/login"),
            RestClient("https://example.test/gateway/", "k"),
        )
        try:
            assert await absolute._resolved_sso_login_url() == "https://sso.example.com/"
            assert await relative._resolved_sso_login_url() == "https://example.test/sso/login"
            assert not calls
        finally:
            await absolute.aclose()
            await relative.aclose()


@pytest.mark.asyncio
async def test_click_on_a_login_page_returns_the_hint_through_the_tool_result() -> None:
    plugins = PluginManager()
    browser = runtime()
    fake = FakeBrowser()
    browser._browser = fake
    browser.register(plugins)
    try:
        await plugins.execute(
            context(), ToolCall(name="taiyiflow-in-chrome__tabs_create", arguments={})
        )
        page = fake.contexts[0].pages[0]
        page.url = LOGIN
        clicked = await plugins.execute(
            context(), ToolCall(name="taiyiflow-in-chrome__click", arguments={"selector": "#x"})
        )
        assert clicked.success
        assert clicked.result == '{"clicked":true}\n\n' + LOGIN_GATE_HINT.format(url=LOGIN)

        page.url = "https://example.com/home"
        normal = await plugins.execute(
            context(), ToolCall(name="taiyiflow-in-chrome__tabs_context", arguments={})
        )
        assert normal.result["tabs"][0]["url"] == "https://example.com/home", (
            "tabs_context is not probed"
        )
    finally:
        await plugins.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["navigate", "tabs_create"])
async def test_navigation_tools_return_the_hint_on_a_login_page(action: str) -> None:
    plugins = PluginManager()
    browser = runtime(
        BrowserSettings(mode=BrowserMode.HEADLESS, allowed_hosts=frozenset({"localhost"}))
    )
    fake = FakeBrowser()
    browser._browser = fake
    browser.register(plugins)
    try:
        if action == "navigate":
            # navigate drives an existing tab; it is not a gate before the navigation.
            opened = await plugins.execute(
                context(),
                ToolCall(
                    name="taiyiflow-in-chrome__tabs_create",
                    arguments={"url": "http://localhost/home"},
                ),
            )
            assert isinstance(opened.result, dict)
        result = await plugins.execute(
            context(),
            ToolCall(name=f"taiyiflow-in-chrome__{action}", arguments={"url": PAGE}),
        )
        assert result.success
        serialized, hint = result.result.split("\n\n", 1)
        assert json.loads(serialized)["url"] == PAGE
        assert hint == LOGIN_GATE_HINT.format(url=PAGE)
    finally:
        await plugins.aclose()


def test_worker_config_loads_login_gate_and_request_user_action_settings(tmp_path: Path) -> None:
    config_path = tmp_path / "worker.yml"
    config_path.write_text(
        f"""
base-url: https://example.test
auth:
  type: API_KEY
  token-secret: TAIYIFLOW_API_KEY
identity:
  worker-id: worker-1
  display-name: Worker
workspace: {tmp_path / "workspace"}
tools:
  request-user-action:
    enabled: true
  browser:
    mode: HEADLESS
    login-gate-detection: false
    login-path-patterns: ['/auth/oauth']
    sso-login-url: https://sso.example.com/login
""",
        encoding="utf-8",
    )
    config = WorkerConfig.load(config_path)
    assert config.tools.request_user_action.enabled is True
    browser = config.tools.browser
    assert browser.login_gate_detection is False
    assert browser.login_path_patterns == ("/auth/oauth",)
    assert browser.sso_login_url == "https://sso.example.com/login"
    settings = browser.create_settings({})
    assert settings.login_gate_detection is False
    assert settings.login_path_patterns == ("/auth/oauth",)
    assert settings.sso_login_url == "https://sso.example.com/login"

    minimal = tmp_path / "minimal.yml"
    minimal.write_text(
        f"""
base-url: https://example.test
auth:
  type: API_KEY
  token-secret: TAIYIFLOW_API_KEY
identity:
  worker-id: worker-1
  display-name: Worker
workspace: {tmp_path / "workspace"}
""",
        encoding="utf-8",
    )
    defaults = WorkerConfig.load(minimal).tools
    assert defaults.request_user_action.enabled is False
    assert defaults.browser.login_gate_detection is True
    assert defaults.browser.login_path_patterns == ()
    assert defaults.browser.sso_login_url is None
