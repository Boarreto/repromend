# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Testes da CLI `repromend audit-pr`."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from repromend.daemon import cli
from repromend.daemon.proactive import auditor as proactive_auditor
from repromend.schemas.proactive import PRChangeSet, ProactiveFinding, ProactiveReport


@pytest.fixture(autouse=True)
def _no_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    # Criar o SandboxRunner já conecta ao Docker, e estes testes trocam a auditoria por um dublê.
    monkeypatch.setattr(cli, "SandboxRunner", lambda *_args, **_kwargs: object())


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return result.stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.name=teste",
        "-c",
        "user.email=teste@exemplo.local",
        "commit",
        "-q",
        "-m",
        message,
    )
    return _git(repo, "rev-parse", "HEAD")


def _make_repo(tmp_path: Path, *, fail_check: bool = False) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "app" / "estoque").mkdir(parents=True)
    (repo / "app" / "estoque" / "service.py").write_text(
        "def saldo(x):\n    return x\n", encoding="utf-8"
    )
    (repo / "agent-scope.yaml").write_text(
        "version: 1\n"
        "agents:\n"
        "  - name: estoque\n"
        "    owner_paths: ['app/estoque/**']\n"
        "    test_commands: {unit: 'pytest'}\n"
        "    proactive:\n"
        "      enabled: true\n"
        f"      fail_check_on_bug_found: {'true' if fail_check else 'false'}\n",
        encoding="utf-8",
    )
    _commit(repo, "base")

    _git(repo, "checkout", "-q", "-b", "feat/ajuste")
    (repo / "app" / "estoque" / "service.py").write_text(
        "def saldo(x):\n    return x - 1\n", encoding="utf-8"
    )
    _commit(repo, "pr")
    return repo


def test_audit_pr_exits_2_when_core_not_implemented(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # O núcleo já existe; o dublê simula uma instalação em que ele ainda não está pronto.
    def not_ready(*_args: Any, **_kwargs: Any) -> ProactiveReport:
        raise NotImplementedError("núcleo fora desta versão")

    monkeypatch.setattr(proactive_auditor, "audit_changeset", not_ready)
    repo = _make_repo(tmp_path)
    state = tmp_path / "state"

    result = CliRunner().invoke(
        cli.app,
        [
            "audit-pr",
            "--base",
            "main",
            "--head",
            "HEAD",
            "--repo-path",
            str(repo),
            "--state-dir",
            str(state),
        ],
    )

    assert result.exit_code == 2
    assert "ainda não disponível" in result.output.lower()


def test_audit_pr_clean_report_exits_0_and_supports_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path, fail_check=True)
    state = tmp_path / "state"
    seen: dict[str, Any] = {}

    def fake_audit(
        changeset: PRChangeSet,
        agent: Any,
        sandbox: Any,
        *,
        repo_path: Path,
        state_dir: Path,
        model: str,
        **_: Any,
    ) -> ProactiveReport:
        seen.update(
            agent_name=agent.name,
            repo_path=repo_path,
            state_dir=state_dir,
            model=model,
            pr_number=changeset.pr_number,
        )
        return ProactiveReport(
            agent_name=changeset.agent_name,
            base_sha=changeset.base_sha,
            head_sha=changeset.head_sha,
            pr_number=changeset.pr_number,
            status="clean",
            summary="Nenhum bug encontrado.",
            tests_tried=3,
            tests_discarded=1,
        )

    monkeypatch.setattr(proactive_auditor, "audit_changeset", fake_audit)

    result = CliRunner().invoke(
        cli.app,
        [
            "audit-pr",
            "--base",
            "main",
            "--head",
            "HEAD",
            "--repo-path",
            str(repo),
            "--state-dir",
            str(state),
            "--model",
            "manual/piloto",
            "--pr-number",
            "12",
            "--json",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert len(payload) == 1
    assert payload[0]["agent_name"] == "estoque"
    assert payload[0]["status"] == "clean"
    assert seen["model"] == "manual/piloto"
    assert seen["pr_number"] == 12
    assert (state / "pr_drafts" / "proactive_12_estoque.md").is_file()


@pytest.mark.parametrize(("fail_check", "expected_exit"), [(False, 0), (True, 1)])
def test_audit_pr_findings_respects_fail_check_on_bug_found(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail_check: bool,
    expected_exit: int,
) -> None:
    repo = _make_repo(tmp_path, fail_check=fail_check)
    state = tmp_path / "state"
    posted_dry_runs: list[bool | None] = []

    def fake_audit(
        changeset: PRChangeSet,
        agent: Any,
        sandbox: Any,
        *,
        repo_path: Path,
        state_dir: Path,
        model: str,
        **_: Any,
    ) -> ProactiveReport:
        return ProactiveReport(
            agent_name=changeset.agent_name,
            base_sha=changeset.base_sha,
            head_sha=changeset.head_sha,
            pr_number=changeset.pr_number,
            status="findings",
            summary="1 bug provado.",
            findings=[
                ProactiveFinding(
                    kind="edge_case",
                    title="Saldo negativo",
                    file="app/estoque/service.py",
                    evidence="AssertionError",
                )
            ],
            tests_tried=2,
            tests_discarded=0,
        )

    real_post = cli.post_report

    def spy_post(*args: Any, **kwargs: Any) -> Any:
        posted_dry_runs.append(kwargs.get("dry_run"))
        return real_post(*args, **kwargs)

    monkeypatch.setattr(proactive_auditor, "audit_changeset", fake_audit)
    monkeypatch.setattr(cli, "post_report", spy_post)

    result = CliRunner().invoke(
        cli.app,
        [
            "audit-pr",
            "--repo-path",
            str(repo),
            "--state-dir",
            str(state),
            "--pr-number",
            "9",
        ],
    )

    assert result.exit_code == expected_exit
    assert posted_dry_runs == [True]
    assert "status=findings" in result.output


def test_audit_pr_comment_flag_disables_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path, fail_check=False)
    state = tmp_path / "state"
    captured: dict[str, Any] = {}

    def fake_audit(changeset: PRChangeSet, *args: Any, **kwargs: Any) -> ProactiveReport:
        return ProactiveReport(
            agent_name=changeset.agent_name,
            base_sha=changeset.base_sha,
            head_sha=changeset.head_sha,
            pr_number=changeset.pr_number,
            status="clean",
            summary="Ok.",
        )

    real_post = cli.post_report

    def spy_post(report: ProactiveReport, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return real_post(report, **kwargs)

    monkeypatch.setattr(proactive_auditor, "audit_changeset", fake_audit)
    monkeypatch.setattr(cli, "post_report", spy_post)

    result = CliRunner().invoke(
        cli.app,
        [
            "audit-pr",
            "--repo-path",
            str(repo),
            "--state-dir",
            str(state),
            "--comment",
        ],
    )

    assert result.exit_code == 0
    assert captured["dry_run"] is False
