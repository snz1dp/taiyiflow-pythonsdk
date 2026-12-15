"""Tests for ${ENV_VAR} / ${ENV_VAR:default} environment-variable substitution in worker.yml.

Mirrors the Java SDK WorkerConfigLoaderTest environment substitution tests.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from taiyiagent.errors import ConfigurationError
from taiyiagent.worker import WorkerConfig


def _loader_with_env(env: dict[str, str]):
    """Return a resolver function backed by a fixed dict (test seam)."""
    return env.get


def test_environment_variable_substitution_resolves_placeholder(tmp_path: Path) -> None:
    config_path = tmp_path / "worker.yml"
    config_path.write_text(
        """
base-url: ${TAIYIFLOW_BASE_URL}
identity:
  worker-id: ${TAIYIFLOW_WORKER_ID}
workspace: /tmp/ws
auth:
  type: API_KEY
  token-secret: TAIYIFLOW_API_KEY
""",
        encoding="utf-8",
    )

    config = WorkerConfig.load(
        config_path,
        environment=_loader_with_env(
            {
                "TAIYIFLOW_BASE_URL": "http://injected:9000",
                "TAIYIFLOW_WORKER_ID": "worker-from-env",
            }
        ),
    )

    assert config.base_url == "http://injected:9000"
    assert config.identity.worker_id == "worker-from-env"


def test_environment_variable_falls_back_to_inline_default_when_unset(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "worker.yml"
    config_path.write_text(
        """
base-url: ${TAIYIFLOW_BASE_URL:http://default:8080}
workspace: ${TAIYIFLOW_WORKSPACE:/var/lib/taiyiflow/worker}
auth:
  type: API_KEY
  token-secret: TAIYIFLOW_API_KEY
""",
        encoding="utf-8",
    )

    # TAIYIFLOW_BASE_URL unset → default used; TAIYIFLOW_WORKSPACE set → env wins.
    config = WorkerConfig.load(
        config_path,
        environment=_loader_with_env({"TAIYIFLOW_WORKSPACE": "/custom/workspace"}),
    )

    assert config.base_url == "http://default:8080"
    assert config.workspace == Path("/custom/workspace")


def test_environment_variable_default_is_overridden_by_env_value(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "worker.yml"
    config_path.write_text(
        """
base-url: ${TAIYIFLOW_BASE_URL:http://default:8080}
workspace: /tmp/ws
auth:
  type: API_KEY
  token-secret: TAIYIFLOW_API_KEY
""",
        encoding="utf-8",
    )

    config = WorkerConfig.load(
        config_path,
        environment=_loader_with_env(
            {
                "TAIYIFLOW_BASE_URL_UNUSED": "x",
                "TAIYIFLOW_BASE_URL": "http://env-wins:1234",
            }
        ),
    )

    assert config.base_url == "http://env-wins:1234"


def test_missing_environment_variable_without_default_fails_fast(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "worker.yml"
    config_path.write_text(
        """
base-url: ${TAIYIFLOW_BASE_URL}
workspace: /tmp/ws
auth:
  type: API_KEY
  token-secret: TAIYIFLOW_API_KEY
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigurationError) as excinfo:
        WorkerConfig.load(config_path, environment=_loader_with_env({}))

    # Reports the variable name only; never leaks any value.
    assert "TAIYIFLOW_BASE_URL" in str(excinfo.value)


def test_missing_environment_variable_error_does_not_leak_secret_values(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "worker.yml"
    config_path.write_text(
        """
base-url: ${TAIYIFLOW_BASE_URL}
auth:
  type: API_KEY
  token-secret: ${TAIYIFLOW_API_KEY}
workspace: /tmp/ws
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigurationError) as excinfo:
        WorkerConfig.load(config_path, environment=_loader_with_env({}))

    message = str(excinfo.value)
    # The first unresolved placeholder (base-url) is reported by name.
    assert "TAIYIFLOW_BASE_URL" in message
    # No value material is present because the variables were never set.
    assert "secret-value" not in message
    assert "tyac-" not in message
    assert "=" not in message


def test_environment_variable_substitution_works_inside_lists_and_nested_structures(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "worker.yml"
    config_path.write_text(
        """
base-url: http://localhost:8080
identity:
  worker-id: worker-1
  abilities:
    - ${TAIYIFLOW_ABILITY_ONE}
    - ${TAIYIFLOW_ABILITY_TWO:files}
workspace: /tmp/ws
auth:
  type: API_KEY
  token-secret: TAIYIFLOW_API_KEY
""",
        encoding="utf-8",
    )

    config = WorkerConfig.load(
        config_path,
        environment=_loader_with_env({"TAIYIFLOW_ABILITY_ONE": "shell"}),
    )

    assert config.identity.abilities == ("shell", "files")


def test_escaped_placeholder_is_emitted_literally(tmp_path: Path) -> None:
    config_path = tmp_path / "worker.yml"
    config_path.write_text(
        """
base-url: $${TAIYIFLOW_LITERAL}
workspace: /tmp/ws
auth:
  type: API_KEY
  token-secret: TAIYIFLOW_API_KEY
""",
        encoding="utf-8",
    )

    config = WorkerConfig.load(config_path, environment=_loader_with_env({}))

    # "$${" escapes to a literal "${" without any environment lookup.
    assert config.base_url == "${TAIYIFLOW_LITERAL}"


def test_config_without_placeholders_is_unaffected(tmp_path: Path) -> None:
    config_path = tmp_path / "worker.yml"
    config_path.write_text(
        """
base-url: http://taiyiflow-platform:8080
identity:
  worker-id: backend-worker-1
workspace: /var/lib/taiyiflow/worker
auth:
  type: API_KEY
  token-secret: TAIYIFLOW_API_KEY
""",
        encoding="utf-8",
    )

    config = WorkerConfig.load(config_path, environment=_loader_with_env({}))

    assert config.base_url == "http://taiyiflow-platform:8080"
    assert config.identity.worker_id == "backend-worker-1"
    assert config.workspace == Path("/var/lib/taiyiflow/worker")
