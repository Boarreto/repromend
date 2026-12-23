# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Testes da opção `--version` e dos comandos `init`, `smoke`, `replay` e `alert-test` da CLI.

Nenhum teste usa Docker, rede ou modelo: a sandbox, o orquestrador e o envio
de alerta são trocados por dublês com `monkeypatch`.
"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from repromend import __version__
from repromend.daemon import api, cli
from repromend.schemas.config import load_scope_config

VALID_CONFIG = (
    "version: 1\n"
    "agents:\n"
    "  - name: estoque\n"
    "    owner_paths: ['app/estoque/**']\n"
    "    test_commands: {unit: 'pytest'}\n"
)


def _write_config(tmp_path: Path) -> Path:
    path = tmp_path / "agent-scope.yaml"
    path.write_text(VALID_CONFIG, encoding="utf-8")
    return path


# ---------- --version ----------


def test_version_prints_the_same_version_as_health() -> None:
    result = CliRunner().invoke(cli.app, ["--version"])

    assert result.exit_code == 0
    assert result.output.strip() == __version__
    assert result.output.strip() == api.health()["version"]


# ---------- init ----------


def test_init_creates_scope_file(tmp_path: Path) -> None:
    target = tmp_path / "agent-scope.yaml"

    result = CliRunner().invoke(cli.app, ["init", "--output", str(target)])

    assert result.exit_code == 0
    assert "Criado" in result.output
    config = load_scope_config(target)
    assert config.agents[0].name == "module-guardian"
    assert config.sandbox.postgres is not None
    assert config.sandbox.base_image == "app-sandbox:test"
    assert config.sandbox.postgres.db == "app_test"
    assert "erp" not in target.read_text(encoding="utf-8").lower()
    assert config.sandbox.setup_commands == ["alembic upgrade head"]


def test_init_minimal_omits_database_and_setup(tmp_path: Path) -> None:
    target = tmp_path / "agent-scope.yaml"

    result = CliRunner().invoke(cli.app, ["init", "--template", "minimal", "--output", str(target)])

    assert result.exit_code == 0
    config = load_scope_config(target)
    assert config.agents[0].name == "module-guardian"
    assert config.sandbox.postgres is None
    assert config.sandbox.base_image == "app-sandbox:test"
    assert "erp" not in target.read_text(encoding="utf-8").lower()
    assert config.sandbox.setup_commands == []
    assert config.sandbox.model_fields_set.isdisjoint({"postgres", "setup_commands"})


def test_init_unknown_template_creates_no_file(tmp_path: Path) -> None:
    target = tmp_path / "agent-scope.yaml"

    result = CliRunner().invoke(cli.app, ["init", "--template", "unknown", "--output", str(target)])

    assert result.exit_code == 2
    assert not target.exists()


@pytest.mark.parametrize("template", ["postgres", "minimal"])
def test_init_refuses_to_overwrite_existing_file(tmp_path: Path, template: str) -> None:
    target = tmp_path / "agent-scope.yaml"
    target.write_text("original\n", encoding="utf-8")

    result = CliRunner().invoke(cli.app, ["init", "--template", template, "--output", str(target)])

    assert result.exit_code == 1
    assert "já existe" in result.output
    assert target.read_text(encoding="utf-8") == "original\n"


@pytest.mark.parametrize("template", ["postgres", "minimal"])
def test_init_rejects_directory_output(tmp_path: Path, template: str) -> None:
    target = tmp_path / "scope-folder"
    target.mkdir()

    result = CliRunner().invoke(cli.app, ["init", "--template", template, "--output", str(target)])

    assert result.exit_code == 1
    assert str(target) in result.stderr
    assert "Traceback" not in result.output
    assert isinstance(result.exception, SystemExit)
    assert target.is_dir()


def test_init_rejects_missing_parent_directory(tmp_path: Path) -> None:
    target = tmp_path / "missing" / "agent-scope.yaml"

    result = CliRunner().invoke(cli.app, ["init", "--output", str(target)])

    assert result.exit_code == 1
    assert "Não foi possível gravar" in result.stderr
    assert str(target) in result.stderr
    assert isinstance(result.exception, SystemExit)
    assert not target.exists()


def test_init_with_folder_output_has_no_traceback(tmp_path: Path) -> None:
    target = tmp_path / "a-folder"
    target.mkdir()

    result = CliRunner().invoke(cli.app, ["init", "--output", str(target)])

    assert result.exit_code == 1
    # Numa pasta, Linux e macOS respondem "já existe"; o Windows nega a permissão.
    assert "Arquivo já existe" in result.output or "Não foi possível gravar" in result.output
    assert str(target) in result.output
    assert "Traceback" not in result.output


# ---------- smoke ----------


def _fake_sandbox_runner(result: Any, seen: dict[str, Any]) -> type:
    class FakeSandboxRunner:
        def __init__(self, repo_path: Path) -> None:
            seen["repo_path"] = repo_path

        def run_validation(self, *, sandbox_cfg: Any, agent_cfg: Any, commit_sha: str) -> Any:
            seen["sandbox_cfg"] = sandbox_cfg
            seen["agent_cfg"] = agent_cfg
            seen["commit_sha"] = commit_sha
            return result

    return FakeSandboxRunner


def _smoke_result(*, success: bool) -> SimpleNamespace:
    return SimpleNamespace(
        run_id="run-1",
        success=success,
        failed_stage=None if success else "unit",
        executions=[
            SimpleNamespace(
                command="pytest tests/estoque -x -q",
                exit_code=0 if success else 1,
                duration_seconds=1.5,
                stdout="3 passed" if success else "",
                stderr="" if success else "1 failed",
            )
        ],
    )


def test_smoke_success_exits_0(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        cli, "SandboxRunner", _fake_sandbox_runner(_smoke_result(success=True), seen)
    )

    result = CliRunner().invoke(cli.app, ["smoke", str(tmp_path), "--agent-name", "estoque"])

    assert result.exit_code == 0
    assert "Sucesso: True" in result.output
    assert "3 passed" in result.output
    assert seen["repo_path"] == tmp_path.resolve()
    assert seen["agent_cfg"].name == "estoque"
    assert seen["commit_sha"] == "HEAD"


def test_smoke_failure_exits_1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        cli, "SandboxRunner", _fake_sandbox_runner(_smoke_result(success=False), seen)
    )

    result = CliRunner().invoke(cli.app, ["smoke", str(tmp_path)])

    assert result.exit_code == 1
    assert "Sucesso: False" in result.output
    assert "STDERR: 1 failed" in result.output


def test_smoke_unknown_agent_exits_1_without_running_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        cli, "SandboxRunner", _fake_sandbox_runner(_smoke_result(success=True), seen)
    )

    result = CliRunner().invoke(cli.app, ["smoke", str(tmp_path), "--agent-name", "nao-existe"])

    assert result.exit_code == 1
    assert "Agente não encontrado: nao-existe" in result.output
    assert seen == {}


# ---------- replay ----------


def _event() -> SimpleNamespace:
    return SimpleNamespace(
        event_id="evento-1",
        culprit_file="app/estoque/service.py",
        commit_sha="abc123",
    )


def _replay_setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    triage: Any = None,
    agent_found: bool = True,
    outcome: Any = None,
    context_error: bool = False,
) -> dict[str, Any]:
    """Troca workspace, store, triagem, contexto, orquestrador e PR por dublês."""
    _write_config(tmp_path)
    seen: dict[str, Any] = {"progress": [], "saved": []}

    monkeypatch.setattr(
        cli,
        "resolve_workspace",
        lambda repo_path, state_dir: SimpleNamespace(repo=tmp_path, state_dir=tmp_path / "state"),
    )
    monkeypatch.setattr(cli, "protect_state_dir", lambda path: None)

    class FakeEventStore:
        def __init__(self, state_dir: Path) -> None:
            seen["state_dir"] = state_dir

        def load_event(self, event_id: str) -> SimpleNamespace:
            seen["loaded_event_id"] = event_id
            return _event()

        def append_progress(self, event_id: str, step: str, data: Any) -> None:
            seen["progress"].append((event_id, step, data))

        def save_outcome(
            self, event_id: str, agent_name: str, saved_outcome: Any, pr_result: Any
        ) -> None:
            seen["saved"].append((event_id, agent_name, saved_outcome, pr_result))

    monkeypatch.setattr(cli, "EventStore", FakeEventStore)
    monkeypatch.setattr(
        cli,
        "match_agent_for_file",
        lambda culprit_file, config: config.agents[0] if agent_found else None,
    )
    monkeypatch.setattr(cli, "triage_event", lambda event, config: triage)

    def fake_build_context(*args: Any, **kwargs: Any) -> SimpleNamespace:
        if context_error:
            raise ValueError("sem contexto para o arquivo")
        seen["context_args"] = args
        seen["context_kwargs"] = kwargs
        return SimpleNamespace()

    monkeypatch.setattr(cli, "build_scope_context", fake_build_context)

    class FakeOrchestrator:
        def __init__(self, **kwargs: Any) -> None:
            seen["orchestrator_kwargs"] = kwargs

        def heal(self, *, event: Any, sandbox_cfg: Any, context: Any) -> Any:
            seen["healed_event"] = event
            return outcome

    monkeypatch.setattr(cli, "HealingOrchestrator", FakeOrchestrator)
    monkeypatch.setattr(
        cli, "SandboxRunner", _fake_sandbox_runner(_smoke_result(success=True), seen)
    )

    class FakePRCreator:
        def __init__(self, *, dry_run: bool, drafts_dir: Path) -> None:
            seen["pr_dry_run"] = dry_run
            seen["pr_drafts_dir"] = drafts_dir

        def create_fix_pr(
            self, agent_name: str, event: Any, fixed_outcome: Any, **kwargs: Any
        ) -> SimpleNamespace:
            seen["pr_agent"] = agent_name
            return SimpleNamespace(message="PR rascunho salvo.", pr_url=None)

    monkeypatch.setattr(cli, "GitHubPRCreator", FakePRCreator)
    return seen


def _invoke_replay(tmp_path: Path, event_id: str = "evento-1") -> Any:
    return CliRunner().invoke(
        cli.app,
        [
            "replay",
            event_id,
            "--repo-path",
            str(tmp_path),
            "--scope-file",
            str(tmp_path / "agent-scope.yaml"),
        ],
    )


def test_replay_missing_event_exits_1_without_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Store de verdade (pasta vazia): o evento não existe no disco.
    _write_config(tmp_path)
    monkeypatch.setattr(
        cli,
        "resolve_workspace",
        lambda repo_path, state_dir: SimpleNamespace(repo=tmp_path, state_dir=tmp_path / "state"),
    )
    monkeypatch.setattr(cli, "protect_state_dir", lambda path: None)

    result = _invoke_replay(tmp_path, "evento-que-nao-existe")

    assert result.exit_code == 1
    assert "Evento não encontrado: evento-que-nao-existe" in result.output
    assert "Traceback" not in result.output


def test_replay_external_triage_stops_before_the_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    diagnosis = SimpleNamespace(
        service="pagamentos",
        diagnosis="O provedor está fora do ar.",
        action="Aguarde o provedor voltar.",
        rule="mensagem de timeout do provedor",
    )
    seen = _replay_setup(tmp_path, monkeypatch, triage=diagnosis)

    result = _invoke_replay(tmp_path)

    assert result.exit_code == 0
    assert "Problema externo (pagamentos)" in result.output
    assert "Aguarde o provedor voltar." in result.output
    assert "--skip-triage" in result.output
    assert "orchestrator_kwargs" not in seen
    assert seen["saved"] == []


def test_replay_file_outside_owner_paths_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _replay_setup(tmp_path, monkeypatch, agent_found=False)

    result = _invoke_replay(tmp_path)

    assert result.exit_code == 1
    assert "fora de qualquer owner_paths" in result.output
    assert "orchestrator_kwargs" not in seen


def test_replay_context_error_exits_1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _replay_setup(tmp_path, monkeypatch, context_error=True)

    result = _invoke_replay(tmp_path)

    assert result.exit_code == 1
    assert "Erro: sem contexto para o arquivo" in result.output


def test_replay_fixed_outcome_saves_draft_pr_and_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome = SimpleNamespace(status="fixed", iterations_used=2, last_stderr=None)
    seen = _replay_setup(tmp_path, monkeypatch, outcome=outcome)

    result = _invoke_replay(tmp_path)

    assert result.exit_code == 0
    assert "Resultado: status=fixed | iterações=2" in result.output
    assert "PR rascunho salvo." in result.output
    assert seen["pr_dry_run"] is True
    assert seen["pr_agent"] == "estoque"
    assert seen["saved"][0][0] == "evento-1"
    assert seen["saved"][0][1] == "estoque"
    assert seen["saved"][0][2] is outcome
    assert seen["progress"][0][1] == "pr"


def test_replay_unfixed_outcome_shows_stderr_and_saves_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome = SimpleNamespace(status="repro_failed", iterations_used=1, last_stderr="assert falhou")
    seen = _replay_setup(tmp_path, monkeypatch, outcome=outcome)

    result = _invoke_replay(tmp_path)

    assert result.exit_code == 0
    assert "Resultado: status=repro_failed | iterações=1" in result.output
    assert "assert falhou" in result.output
    assert "pr_dry_run" not in seen
    assert seen["saved"][0][3] is None


# ---------- alert-test ----------


def test_alert_test_without_webhook_url_exits_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[Any] = []
    monkeypatch.setattr(cli.alerts, "webhook_url", lambda: None)
    monkeypatch.setattr(cli.alerts, "send_alert", lambda *args: sent.append(args) or (True, "ok"))

    result = CliRunner().invoke(cli.app, ["alert-test"])

    assert result.exit_code == 1
    assert cli.alerts.ALERT_URL_ENV in result.output
    assert sent == []


def test_alert_test_success_sends_sample_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake_send(payload: Any, url: str, token: str | None) -> tuple[bool, str]:
        seen["payload"] = payload
        seen["url"] = url
        seen["token"] = token
        return True, "enviado (HTTP 200)"

    monkeypatch.setattr(cli.alerts, "webhook_url", lambda: "https://example.invalid/hook")
    monkeypatch.setattr(cli.alerts, "sample_alert", lambda: {"text": "alerta de teste"})
    monkeypatch.setattr(cli.alerts, "send_alert", fake_send)
    monkeypatch.setenv(cli.alerts.ALERT_TOKEN_ENV, "token-de-teste")

    result = CliRunner().invoke(cli.app, ["alert-test"])

    assert result.exit_code == 0
    assert "Alerta de teste: enviado (HTTP 200)" in result.output
    assert seen == {
        "payload": {"text": "alerta de teste"},
        "url": "https://example.invalid/hook",
        "token": "token-de-teste",
    }


def test_alert_test_failed_send_exits_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli.alerts, "webhook_url", lambda: "https://example.invalid/hook")
    monkeypatch.setattr(cli.alerts, "sample_alert", lambda: {"text": "alerta de teste"})
    monkeypatch.setattr(
        cli.alerts,
        "send_alert",
        lambda payload, url, token: (False, "o webhook respondeu HTTP 500"),
    )
    monkeypatch.delenv(cli.alerts.ALERT_TOKEN_ENV, raising=False)

    result = CliRunner().invoke(cli.app, ["alert-test"])

    assert result.exit_code == 1
    assert "o webhook respondeu HTTP 500" in result.output
