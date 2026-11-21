from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from taiyiagent import (
    BrowserPermissionMode,
    PermissionPolicy,
    PermissionRule,
    PermissionRuleAction,
    PermissionSettings,
    ToolCategory,
    WriteConfirmation,
)
from taiyiagent.errors import ConfigurationError
from taiyiagent.worker.cli import build_worker
from taiyiagent.worker.config import (
    WorkerConfig,
    WorkerPermissionConfig,
    WorkerPermissionRuleConfig,
)

YAML_BASE = """
base-url: https://taiyi.test
auth:
  type: api_key
  token-secret: TEST_TOKEN
identity:
  worker-id: worker-1
  display-name: Worker
workspace: {workspace}
extensions:
  identity-validator: worker_permission_test_extensions:validator
"""

YAML_PERMISSION = """
permission-policy: confirm
permission:
  rules:
    - action: deny
      command-prefix: rm
    - action: ask
      tool-name: schedule_delete
    - action: bogus
      tool-name: " Shell "
      command-prefix: " RM "
    - action: allow
  write-confirmation: direct
  categories:
    shell: auto
    file: readonly
    bogus: auto
    browser: bogus
tools:
  browser:
    permission-mode: follow_a_plan
"""


@pytest.fixture(autouse=True)
def _extension_module() -> object:
    module = ModuleType("worker_permission_test_extensions")
    module.validator = SimpleNamespace(validate=lambda *args: None)
    sys.modules[module.__name__] = module
    yield
    sys.modules.pop(module.__name__, None)


def load_yaml(tmp_path: Path, permission_yaml: str = "") -> WorkerConfig:
    content = YAML_BASE.format(workspace=tmp_path / "workspace") + permission_yaml
    config_path = tmp_path / "worker.yml"
    config_path.write_text(content, encoding="utf-8")
    return WorkerConfig.load(config_path)


def expected_settings() -> PermissionSettings:
    rules = [
        PermissionRule.of("deny", None, "rm"),
        PermissionRule.of("ask", "schedule_delete"),
        PermissionRule.of("bogus", " Shell ", " RM "),
    ]
    return PermissionSettings(
        policy=PermissionPolicy.CONFIRM,
        rules=[rule for rule in rules if rule is not None],
        write_confirmation=WriteConfirmation.DIRECT,
        browser_permission_mode=BrowserPermissionMode.FOLLOW_A_PLAN,
        category_policies={
            ToolCategory.SHELL: PermissionPolicy.AUTO,
            ToolCategory.FILE: PermissionPolicy.READONLY,
        },
    )


def assert_settings_equal(actual: PermissionSettings, expected: PermissionSettings) -> None:
    assert actual.policy is expected.policy
    assert actual.rules == expected.rules
    assert actual.write_confirmation is expected.write_confirmation
    assert actual.browser_permission_mode is expected.browser_permission_mode
    assert dict(actual.category_policies) == dict(expected.category_policies)


def test_yaml_permission_matches_constructor_layer(tmp_path: Path) -> None:
    config = load_yaml(tmp_path, YAML_PERMISSION)
    assert config.permission_policy is PermissionPolicy.CONFIRM
    assert config.tools.browser.permission_mode == "follow_a_plan"
    assert config.permission.write_confirmation == "direct"
    assert config.permission.rules == (
        WorkerPermissionRuleConfig(action="deny", command_prefix="rm"),
        WorkerPermissionRuleConfig(action="ask", tool_name="schedule_delete"),
        WorkerPermissionRuleConfig(action="bogus", tool_name=" Shell ", command_prefix=" RM "),
        WorkerPermissionRuleConfig(action="allow"),
    )
    from_yaml = config.permission.to_settings(
        config.permission_policy, config.tools.browser.permission_mode
    )
    assert_settings_equal(from_yaml, expected_settings())


def test_yaml_permission_normalization_falls_back_stricter(tmp_path: Path) -> None:
    config = load_yaml(tmp_path, YAML_PERMISSION)
    settings = config.permission.to_settings(config.permission_policy)
    assert settings.rules[2].action is PermissionRuleAction.ASK
    assert settings.rules[2].tool_name == "shell"
    assert settings.rules[2].command_prefix == "rm"
    assert len(settings.rules) == 3
    assert ToolCategory.BROWSER not in settings.category_policies
    assert settings.browser_permission_mode is BrowserPermissionMode.ASK


def test_yaml_without_permission_section_uses_defaults(tmp_path: Path) -> None:
    config = load_yaml(tmp_path)
    settings = config.permission.to_settings(config.permission_policy)
    assert_settings_equal(settings, PermissionSettings(policy=PermissionPolicy.CONFIRM))
    assert config.tools.browser.permission_mode == ""


async def test_build_worker_wires_yaml_permission_into_gate(tmp_path: Path) -> None:
    config = load_yaml(tmp_path, YAML_PERMISSION)
    worker = build_worker(config, {"TEST_TOKEN": "secret-token"})
    try:
        assert_settings_equal(worker.permission_gate.settings, expected_settings())
        assert worker._approval_hook._policy is worker.permission_gate
    finally:
        await worker.aclose()


def test_permission_config_categories_are_defensively_copied() -> None:
    categories = {"shell": "auto"}
    config = WorkerPermissionConfig(categories=categories)
    categories.clear()
    assert dict(config.categories) == {"shell": "auto"}
    with pytest.raises(TypeError):
        config.categories["file"] = "readonly"  # type: ignore[index]


@pytest.mark.parametrize(
    ("fragment", "message"),
    [
        ("permission:\n  rules: not-a-list\n", "permission.rules"),
        ("permission:\n  rules: [just-a-string]\n", "permission.rules"),
        ("permission:\n  categories: [shell]\n", "permission.categories"),
    ],
)
def test_yaml_permission_invalid_shapes_fail_fast(
    tmp_path: Path, fragment: str, message: str
) -> None:
    with pytest.raises(ConfigurationError, match=message):
        load_yaml(tmp_path, fragment)
