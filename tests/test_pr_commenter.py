# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Testes da formatação e publicação de comentários proativos em PR (`pr_commenter.py`)."""

import sys
import types
from pathlib import Path
from typing import Any

import pytest

from repromend.daemon.vcs.pr_commenter import format_report, post_report
from repromend.schemas.proactive import ProactiveFinding, ProactiveReport


class _FakeComment:
    def __init__(self, body: str) -> None:
        self.body = body
        self.html_url = "https://github.com/dono/app/pull/42#issuecomment-7"

    def edit(self, body: str) -> None:
        self.body = body


def _install_fake_github(
    monkeypatch: pytest.MonkeyPatch, *, comments: list[Any], created: list[str]
) -> None:
    class _Pull:
        def get_issue_comments(self) -> list[Any]:
            return comments

        def create_issue_comment(self, body: str) -> Any:
            created.append(body)
            return _FakeComment(body)

    class _Repo:
        def get_pull(self, number: int) -> _Pull:
            return _Pull()

    class _Github:
        def __init__(self, auth: Any) -> None:
            pass

        def get_repo(self, full_name: str) -> _Repo:
            return _Repo()

    fake_mod = types.SimpleNamespace(Auth=types.SimpleNamespace(Token=lambda t: t), Github=_Github)
    monkeypatch.setitem(sys.modules, "github", fake_mod)


def _finding_with_backticks() -> ProactiveFinding:
    return ProactiveFinding(
        kind="invariant",
        title="Saldo negativo permitido por [ataque](https://evil.test) @admin",
        file="app/estoque/service.py",
        function="baixar_saldo",
        test_path="tests/test_edge_saldo.py",
        test_code="def test_saldo_negativo():\n    assert baixar_saldo(-1) >= 0\n",
        evidence="FAILED\n```\n<script>alert(1)</script>\n````\nAssertionError: -1",
        invariant="Nunca aceitar saldo negativo (< 0) @equipe",
    )


def _report(
    status: str = "findings",
    *,
    findings: list[ProactiveFinding] | None = None,
) -> ProactiveReport:
    return ProactiveReport(
        agent_name="estoque",
        base_sha="1111111111111111111111111111111111111111",
        head_sha="2222222222222222222222222222222222222222",
        pr_number=42,
        status=status,  # type: ignore[arg-type]
        summary="Encontrado 1 problema em https://evil.test",
        findings=findings if findings is not None else [_finding_with_backticks()],
        tests_tried=4,
        tests_discarded=2,
        duration_seconds=12.5,
    )


def test_format_report_neutralizes_backticks_and_escapes_untrusted_text() -> None:
    md = format_report(_report())

    assert "PR #42" in md
    assert "Testes descartados:** 2" in md
    assert "def test_saldo_negativo():" in md
    assert "AssertionError: -1" in md
    # Crases dentro da evidência não podem fechar o bloco de código: devem existir só as cercas
    # de abertura/fechamento dos dois blocos (teste + evidência = 4 linhas de cerca ```).
    fence_lines = [line for line in md.splitlines() if line.startswith("```")]
    assert len(fence_lines) == 4
    assert fence_lines[0] == "```python"
    assert fence_lines[1] == "```"
    assert fence_lines[2] == "```text"
    assert fence_lines[3] == "```"
    # Links, HTML e menções fora dos blocos de código são neutralizados.
    assert "[ataque](https://evil.test)" not in md
    assert "@admin" not in md
    assert "@equipe" not in md


def test_post_report_writes_draft_when_no_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_REPO", raising=False)

    result = post_report(
        _report(),
        token=None,
        repo="dono/app",
        dry_run=False,
        drafts_dir=tmp_path / "pr_drafts",
    )

    assert result.posted is False
    assert result.dry_run is True
    assert result.draft_path is not None
    draft = Path(result.draft_path)
    assert draft.name == "proactive_42_estoque.md"
    assert draft.is_file()
    assert "AssertionError: -1" in draft.read_text(encoding="utf-8")


def test_post_report_clean_never_posts_comment_only_saves_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[str] = []
    _install_fake_github(monkeypatch, comments=[], created=created)

    clean = _report(status="clean", findings=[])
    result = post_report(
        clean,
        token="tok-falso-123",
        repo="dono/app",
        dry_run=False,
        drafts_dir=tmp_path / "pr_drafts",
    )

    assert created == []
    assert result.posted is False
    assert result.draft_path is not None
    assert Path(result.draft_path).name == "proactive_42_estoque.md"


def test_post_report_publishes_comment_on_pull_request_when_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: dict[str, Any] = {}

    class _FakePull:
        def get_issue_comments(self) -> list[Any]:
            return []

        def create_issue_comment(self, body: str) -> Any:
            recorded["body"] = body
            return types.SimpleNamespace(
                html_url="https://github.com/dono/app/pull/42#issuecomment-1"
            )

    class _FakeRepo:
        def get_pull(self, number: int) -> _FakePull:
            recorded["pr_number"] = number
            return _FakePull()

    class _FakeGithub:
        def __init__(self, auth: Any) -> None:
            recorded["auth"] = auth

        def get_repo(self, full_name: str) -> _FakeRepo:
            recorded["repo"] = full_name
            return _FakeRepo()

    fake_mod = types.SimpleNamespace(
        Auth=types.SimpleNamespace(Token=lambda t: ("token", t)),
        Github=_FakeGithub,
    )
    monkeypatch.setitem(sys.modules, "github", fake_mod)

    result = post_report(
        _report(),
        token="tok-falso-xyz",
        repo="dono/app",
        dry_run=False,
        drafts_dir=tmp_path / "pr_drafts",
    )

    assert result.posted is True
    assert result.dry_run is False
    assert result.comment_url == "https://github.com/dono/app/pull/42#issuecomment-1"
    assert recorded["auth"] == ("token", "tok-falso-xyz")
    assert recorded["repo"] == "dono/app"
    assert recorded["pr_number"] == 42
    assert "ReproMend Proativo" in recorded["body"]


def test_post_report_updates_previous_comment_instead_of_creating_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from repromend.daemon.vcs.pr_commenter import comment_marker

    old = _FakeComment(f"{comment_marker('estoque')}\nachado antigo")
    other = _FakeComment(f"{comment_marker('pedidos')}\noutro agente")
    created: list[str] = []
    _install_fake_github(monkeypatch, comments=[other, old], created=created)
    args = {"token": "tok-falso", "repo": "dono/app", "dry_run": False}

    with_findings = post_report(_report(), drafts_dir=tmp_path, **args)
    assert created == [] and with_findings.posted
    assert "Saldo negativo" in old.body and "outro agente" in other.body

    # O push seguinte corrigiu o bug: o mesmo comentário passa a dizer que está limpo.
    cleaned = post_report(_report(status="clean", findings=[]), drafts_dir=tmp_path, **args)
    assert created == [] and cleaned.posted
    assert "Saldo negativo" not in old.body and "clean" in old.body
