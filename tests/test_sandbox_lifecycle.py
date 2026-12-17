# SPDX-License-Identifier: MIT
"""Exercise the validation lifecycle with a recording Docker client and a temporary workspace."""

from pathlib import Path
from unittest.mock import Mock

import pytest
from docker.errors import APIError

from repromend.daemon.sandbox import runner
from repromend.schemas.config import (
    AgentScopeConfig,
    PostgresServiceConfig,
    SandboxConfig,
)
from repromend.schemas.config import TestCommandsConfig as Commands


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    client = Mock()
    network = client.networks.create.return_value
    network.name = "validation-network"
    postgres, app = Mock(), Mock()
    postgres.exec_run.return_value = (0, b"")
    app.exec_run.return_value = (0, (b"ok", b""))
    client.containers.run.side_effect = [postgres, app]
    monkeypatch.setattr(runner.docker, "from_env", lambda: client)
    monkeypatch.setenv(runner.WORK_DIR_ENV, str(tmp_path / "work"))
    validator = runner.SandboxRunner(tmp_path, instance="test-daemon")

    # The Docker fake does not mount the clone. Give the workspace a real file
    # so removal is observable on every platform, without relying on a Git install.
    def prepare(workspace: Path, commit: str, patches: dict[str, str]) -> None:
        (workspace / "source.py").write_text("pass\n", encoding="utf-8")

    monkeypatch.setattr(validator, "_prepare_workspace", prepare)
    return validator, client, postgres, app, tmp_path / "work"


def validate(validator: runner.SandboxRunner):
    return validator.run_validation(
        SandboxConfig(postgres=PostgresServiceConfig(), setup_commands=["setup"]),
        AgentScopeConfig(
            name="test",
            owner_paths=["src"],
            lint_command="lint",
            test_commands=Commands(unit="unit", contract="contract"),
        ),
        extra_test_command="repro",
    )


def test_validation_creates_isolated_resources_and_removes_them(sandbox) -> None:
    validator, client, postgres, app, work = sandbox
    result = validate(validator)
    assert result.success
    assert [step.command for step in result.executions] == [
        "setup",
        "lint",
        "repro",
        "unit",
        "contract",
    ]
    network = client.networks.create
    assert network.call_args.kwargs["internal"] is True
    pg_opts, app_opts = (call.kwargs for call in client.containers.run.call_args_list)
    for opts in (pg_opts, app_opts):
        assert opts["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in opts["security_opt"]
        assert (
            opts["labels"]
            == network.call_args.kwargs["labels"]
            == {runner.SANDBOX_LABEL: "test-daemon"}
        )
        assert opts["network"] == network.return_value.name
    assert "/var/lib/postgresql/data" in pg_opts["tmpfs"]
    assert Path(next(iter(app_opts["volumes"]))).parent == work
    app.remove.assert_called_once_with(force=True)
    postgres.remove.assert_called_once_with(force=True)
    network.return_value.remove.assert_called_once_with()
    assert list(work.iterdir()) == []


@pytest.mark.parametrize("failed_stage", ["setup", "lint", "repro", "unit", "contract"])
def test_failed_command_releases_all_resources(sandbox, failed_stage: str) -> None:
    validator, client, postgres, app, work = sandbox

    def execute(cmd: list[str], **kwargs: object):
        return (1 if cmd == ["sh", "-lc", failed_stage] else 0), (b"", b"")

    app.exec_run.side_effect = execute
    result = validate(validator)
    assert not result.success
    assert result.failed_stage == failed_stage
    assert result.executions[-1].command == failed_stage
    app.remove.assert_called_once_with(force=True)
    postgres.remove.assert_called_once_with(force=True)
    client.networks.create.return_value.remove.assert_called_once_with()
    assert list(work.iterdir()) == []


@pytest.mark.parametrize("failed_resource", ["network", "postgres", "app"])
def test_failed_creation_releases_resources_already_owned(sandbox, failed_resource: str) -> None:
    validator, client, postgres, app, work = sandbox
    error = APIError("creation failed")
    network = client.networks.create
    if failed_resource == "network":
        network.side_effect = error
    else:
        client.containers.run.side_effect = (
            [error] if failed_resource == "postgres" else [postgres, error]
        )

    with pytest.raises(APIError, match="creation failed"):
        validate(validator)

    assert list(work.iterdir()) == []
    app.remove.assert_not_called()
    if failed_resource == "app":
        postgres.remove.assert_called_once_with(force=True)
    else:
        postgres.remove.assert_not_called()
    if failed_resource == "network":
        network.return_value.remove.assert_not_called()
    else:
        network.return_value.remove.assert_called_once_with()
