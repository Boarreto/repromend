# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Testes da extração de diff do modo proativo (`diff.py`)."""

import subprocess
from pathlib import Path

import pytest

from repromend.daemon.git_repo import validate_git_ref
from repromend.daemon.proactive.diff import (
    MAX_PATCH_CHARS,
    collect_changesets,
    parse_unified_diff,
)
from repromend.schemas.config import AgentScopeConfig, ScopeFileConfig, TestCommandsConfig
from repromend.schemas.proactive import ProactiveConfig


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


def _scope_config(pedidos_enabled: bool = True) -> ScopeFileConfig:
    return ScopeFileConfig(
        agents=[
            AgentScopeConfig(
                name="estoque",
                owner_paths=["app/estoque/**"],
                test_commands=TestCommandsConfig(unit="pytest tests/estoque"),
                proactive=ProactiveConfig(enabled=True),
            ),
            AgentScopeConfig(
                name="pedidos",
                owner_paths=["app/pedidos/**"],
                test_commands=TestCommandsConfig(unit="pytest tests/pedidos"),
                proactive=ProactiveConfig(enabled=pedidos_enabled),
            ),
        ]
    )


@pytest.fixture
def git_repo_with_pr(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")

    (repo / "app" / "estoque").mkdir(parents=True)
    (repo / "app" / "pedidos").mkdir(parents=True)
    (repo / "docs").mkdir()

    (repo / "app" / "estoque" / "service.py").write_text(
        "def saldo(x):\n    return x\n", encoding="utf-8"
    )
    # Com CRLF, a similaridade deste par cai abaixo do limite padrão de 50% do Git.
    (repo / "app" / "estoque" / "antigo.py").write_text(
        "def mover():\n    a = 1\n    b = 2\n    return a + b\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "app" / "estoque" / "remover.py").write_text("TEMP = True\n", encoding="utf-8")
    (repo / "app" / "pedidos" / "routes.py").write_text(
        "def criar():\n    return 1\n", encoding="utf-8"
    )
    (repo / "docs" / "nota.md").write_text("inicial\n", encoding="utf-8")
    base_sha = _commit(repo, "base")

    _git(repo, "checkout", "-q", "-b", "feat/pr")
    # Modificado (estoque)
    (repo / "app" / "estoque" / "service.py").write_text(
        "def saldo(x):\n    if x < 0:\n        raise ValueError('negativo')\n    return x\n",
        encoding="utf-8",
    )
    # Adicionado (estoque)
    (repo / "app" / "estoque" / "novo.py").write_text(
        "def novo():\n    return 42\n", encoding="utf-8"
    )
    # Renomeado (estoque) com alteração para garantir detecção de rename + changed_lines
    (repo / "app" / "estoque" / "antigo.py").unlink()
    (repo / "app" / "estoque" / "renomeado.py").write_text(
        "def mover():\n    a = 1\n    b = 2\n    c = 3\n    return a + b + c\n",
        encoding="utf-8",
        newline="\n",
    )
    # Removido (estoque)
    (repo / "app" / "estoque" / "remover.py").unlink()
    # Modificado (pedidos)
    (repo / "app" / "pedidos" / "routes.py").write_text(
        "def criar():\n    return 2\n", encoding="utf-8"
    )
    # Fora de escopo
    (repo / "docs" / "nota.md").write_text("atualizada\n", encoding="utf-8")
    head_sha = _commit(repo, "mudancas do pr")
    return repo, base_sha, head_sha


def test_collect_changesets_groups_two_agents_handles_rename_remove_and_ignores_out_of_scope(
    git_repo_with_pr: tuple[Path, str, str],
) -> None:
    repo, base_sha, head_sha = git_repo_with_pr
    changesets = collect_changesets(
        repo,
        "main",
        "HEAD",
        _scope_config(),
        repo="dono/app",
        pr_number=17,
        title="Ajusta estoque e pedidos",
    )

    assert [cs.agent_name for cs in changesets] == ["estoque", "pedidos"]

    estoque = changesets[0]
    assert estoque.base_sha == base_sha
    assert estoque.head_sha == head_sha
    assert estoque.repo == "dono/app"
    assert estoque.pr_number == 17
    assert estoque.title == "Ajusta estoque e pedidos"

    by_path = {f.path: f for f in estoque.files}
    assert set(by_path) == {
        "app/estoque/service.py",
        "app/estoque/novo.py",
        "app/estoque/renomeado.py",
        "app/estoque/remover.py",
    }

    assert by_path["app/estoque/service.py"].status == "modified"
    assert by_path["app/estoque/service.py"].changed_lines == [2, 3]

    assert by_path["app/estoque/novo.py"].status == "added"
    assert by_path["app/estoque/novo.py"].changed_lines == [1, 2]

    assert by_path["app/estoque/renomeado.py"].status == "renamed"
    assert by_path["app/estoque/renomeado.py"].previous_path == "app/estoque/antigo.py"
    assert by_path["app/estoque/renomeado.py"].changed_lines == [4, 5]

    assert by_path["app/estoque/remover.py"].status == "removed"
    assert by_path["app/estoque/remover.py"].changed_lines == []

    pedidos = changesets[1]
    assert [f.path for f in pedidos.files] == ["app/pedidos/routes.py"]
    assert pedidos.files[0].status == "modified"
    assert pedidos.files[0].changed_lines == [2]


def test_collect_changesets_skips_agents_with_proactive_disabled(
    git_repo_with_pr: tuple[Path, str, str],
) -> None:
    repo, _, _ = git_repo_with_pr
    changesets = collect_changesets(repo, "main", "HEAD", _scope_config(pedidos_enabled=False))
    assert [cs.agent_name for cs in changesets] == ["estoque"]


def test_patch_is_truncated_at_20000_chars_with_notice(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "app" / "estoque").mkdir(parents=True)
    (repo / "app" / "estoque" / "grande.py").write_text("x = 0\n", encoding="utf-8")
    _commit(repo, "base")

    linhas = [f"v_{i} = '{'a' * 80}'\n" for i in range(400)]
    (repo / "app" / "estoque" / "grande.py").write_text("".join(linhas), encoding="utf-8")
    _commit(repo, "grande")

    changesets = collect_changesets(repo, "HEAD~1", "HEAD", _scope_config())
    assert len(changesets) == 1
    changed = changesets[0].files[0]
    assert len(changed.patch) == MAX_PATCH_CHARS
    assert "truncado" in changed.patch
    # Todas as linhas adicionadas continuam registradas mesmo com o patch truncado.
    assert len(changed.changed_lines) == 400


@pytest.mark.parametrize("bad", ["-c", "--output=/tmp/x", "main..HEAD", "", "a b", "ref:bad"])
def test_validate_git_ref_rejects_unsafe_values(bad: str) -> None:
    with pytest.raises(ValueError):
        validate_git_ref(bad)


def test_parse_unified_diff_drops_unsafe_paths() -> None:
    unsafe_diff = (
        "diff --git a/../fora.py b/../fora.py\n"
        "--- a/../fora.py\n"
        "+++ b/../fora.py\n"
        "@@ -1 +1 @@\n"
        "-a\n"
        "+b\n"
        "diff --git a/etc/passwd b//etc/passwd\n"
        "--- a/etc/passwd\n"
        "+++ b//etc/passwd\n"
        "@@ -1 +1 @@\n"
        "-a\n"
        "+b\n"
        "diff --git a/app/estoque/ok.py b/app/estoque/ok.py\n"
        "--- a/app/estoque/ok.py\n"
        "+++ b/app/estoque/ok.py\n"
        "@@ -1 +1 @@\n"
        "-a\n"
        "+b\n"
    )
    files = parse_unified_diff(unsafe_diff)
    assert [f.path for f in files] == ["app/estoque/ok.py"]
