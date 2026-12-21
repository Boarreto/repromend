# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import time
from pathlib import Path

import pytest

from repromend.daemon.orchestrator.loop import HealingOrchestrator, PatchProposal
from repromend.daemon.sandbox.runner import (
    TIMEOUT_EXIT_CODE,
    SandboxRunner,
    postgres_env_vars,
)
from repromend.daemon.scope.ast_mapper import match_agent_for_file, normalize_repo_path
from repromend.schemas.config import (
    AgentScopeConfig,
    PostgresServiceConfig,
    SandboxConfig,
    ScopeFileConfig,
    TestCommandsConfig,
)
from repromend.schemas.events import ErrorEvent


def _agent(owner_paths: list[str]) -> AgentScopeConfig:
    return AgentScopeConfig(
        name="inventory-guardian",
        owner_paths=owner_paths,
        test_commands=TestCommandsConfig(unit="pytest tests"),
    )


def _orchestrator(state_dir: Path = Path(".repromend")) -> HealingOrchestrator:
    return HealingOrchestrator(model="mock", runner=None, state_dir=state_dir)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("./app/x.py", "app/x.py"),
        ("././app/x.py", "app/x.py"),
        (".github/workflows/ci.yml", ".github/workflows/ci.yml"),
        ("../app/x.py", "../app/x.py"),
        ("app\\modules\\x.py", "app/modules/x.py"),
    ],
)
def test_normalize_repo_path_strips_only_literal_prefix(raw: str, expected: str) -> None:
    assert normalize_repo_path(raw) == expected


@pytest.mark.parametrize(
    "path",
    [
        "../app/modules/estoque/x.py",
        "./../app/modules/estoque/x.py",
        "app/modules/estoque/../../../etc/passwd",
    ],
)
def test_guardrail_blocks_leading_parent_traversal(path: str) -> None:
    err = _orchestrator()._validate_guardrails({path: "x"}, _agent(["app/modules/estoque/**"]))
    assert err is not None and "traversal" in err


@pytest.mark.parametrize("path", ["/app/modules/estoque/x.py", "C:/app/modules/estoque/x.py"])
def test_guardrail_blocks_absolute_paths(path: str) -> None:
    err = _orchestrator()._validate_guardrails({path: "x"}, _agent(["*/app/modules/estoque/**"]))
    assert err is not None and "absoluto" in err


def test_dot_directories_keep_their_name() -> None:
    agent = _agent([".github/**"])
    assert _orchestrator()._validate_guardrails({".github/workflows/ci.yml": "x"}, agent) is None
    assert match_agent_for_file("./.github/workflows/ci.yml", ScopeFileConfig(agents=[agent]))
    # Antes, `.github/` virava `github/` e casava com um owner_path errado.
    other = _agent(["github/**"])
    err = _orchestrator()._validate_guardrails({".github/workflows/ci.yml": "x"}, other)
    assert err is not None and "owner_paths" in err


def test_memory_is_written_under_state_dir_not_repo(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    event = ErrorEvent(
        event_id="e1",
        fingerprint="f1",
        exception_type="ValueError",
        exception_message="saldo negativo",
        culprit_file="app/modules/estoque/service.py",
        culprit_function="baixar",
        frames=[],
    )
    proposal = PatchProposal(
        root_cause="faltava checagem", files={}, learned_invariant="Saldo nunca < 0"
    )
    _orchestrator(state_dir)._append_memory("estoque-guardian", event, proposal)

    memory = (state_dir / "memory" / "estoque-guardian.md").read_text(encoding="utf-8")
    assert "Saldo nunca < 0" in memory


class _SlowContainer:
    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.killed = False

    def exec_run(self, cmd: list[str], demux: bool) -> tuple[int, tuple[bytes, bytes]]:
        deadline = time.monotonic() + self.delay
        while time.monotonic() < deadline and not self.killed:
            time.sleep(0.01)
        return (137 if self.killed else 0), (b"out", b"")

    def kill(self) -> None:
        self.killed = True


def test_exec_times_out_and_kills_container() -> None:
    runner = SandboxRunner.__new__(SandboxRunner)
    container = _SlowContainer(delay=5)

    started = time.monotonic()
    result = runner._exec(container, "pytest -q", timeout_seconds=1)  # type: ignore[arg-type]

    assert time.monotonic() - started < 3
    assert container.killed
    assert result.exit_code == TIMEOUT_EXIT_CODE
    assert "1s" in result.stderr


def test_exec_within_timeout_returns_output() -> None:
    runner = SandboxRunner.__new__(SandboxRunner)
    container = _SlowContainer(delay=0)

    result = runner._exec(container, "echo", timeout_seconds=5)  # type: ignore[arg-type]

    assert result.exit_code == 0
    assert result.stdout == "out"
    assert not container.killed


def test_postgres_env_vars_expose_plain_libpq_url() -> None:
    pg = PostgresServiceConfig(user="u", password="p", db="d")
    env = postgres_env_vars(pg, "cg-pg-1")

    assert env["DATABASE_URL"] == "postgresql+psycopg://u:p@cg-pg-1:5432/d"
    assert env["REPROMEND_PG_URL"] == "postgresql://u:p@cg-pg-1:5432/d"
    assert env["REPROMEND_PG_HOST"] == "cg-pg-1"


def test_sandbox_env_is_parsed() -> None:
    cfg = SandboxConfig.model_validate({"env": {"APP_ENV": "development"}, "timeout_seconds": 600})
    assert cfg.env == {"APP_ENV": "development"}
    assert cfg.timeout_seconds == 600


def test_container_runs_as_host_user_on_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    # No Linux, o workspace é 700 do usuário do daemon e o container roda com
    # cap_drop=ALL: como root ele não lê os arquivos (falhou assim no CI).
    from repromend.daemon.sandbox import runner as runner_module

    monkeypatch.setattr(runner_module.os, "getuid", lambda: 1001, raising=False)
    monkeypatch.setattr(runner_module.os, "getgid", lambda: 127, raising=False)
    assert runner_module.container_user() == "1001:127"

    monkeypatch.delattr(runner_module.os, "getuid")
    assert runner_module.container_user() is None
