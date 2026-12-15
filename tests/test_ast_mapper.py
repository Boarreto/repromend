# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import subprocess
from pathlib import Path

import pytest

from repromend.daemon.scope.ast_mapper import build_scope_context, extract_public_signatures
from repromend.schemas.config import AgentScopeConfig, TestCommandsConfig


def test_extract_public_signatures_strips_function_bodies() -> None:
    sigs = extract_public_signatures(
        "from decimal import Decimal\n\n"
        "class PedidoSchema:\n"
        "    def calcular_total(self, qtd: int, preco: Decimal) -> Decimal:\n"
        "        segredo_interno = qtd * preco\n"
        "        return segredo_interno\n"
    )
    assert "from decimal import Decimal" in sigs
    assert "class PedidoSchema:" in sigs
    assert "def calcular_total(self, qtd: int, preco: Decimal) -> Decimal: ..." in sigs
    assert "segredo_interno" not in sigs


def test_build_scope_context_reads_memory_and_scope(tmp_path: Path) -> None:
    mod_dir = tmp_path / "app" / "modules" / "estoque"
    mod_dir.mkdir(parents=True)
    (mod_dir / "service.py").write_text("def baixar():\n    return 1\n", encoding="utf-8")

    state_dir = tmp_path / "state"
    mem_dir = state_dir / "memory"
    mem_dir.mkdir(parents=True)
    (mem_dir / "estoque-guardian.md").write_text("- Nunca permitir saldo < 0\n", encoding="utf-8")

    agent = AgentScopeConfig(
        name="estoque-guardian",
        owner_paths=["app/modules/estoque/**"],
        test_commands=TestCommandsConfig(unit="pytest tests/estoque"),
    )

    bundle = build_scope_context(
        tmp_path, agent, "app/modules/estoque/service.py", state_dir
    )
    assert "app/modules/estoque/service.py" in bundle.scope_files
    assert "Nunca permitir saldo < 0" in bundle.module_memory
    assert not (tmp_path / ".repromend").exists()


def test_culprit_file_always_in_scope_and_first(tmp_path: Path) -> None:
    mod_dir = tmp_path / "app" / "modules" / "estoque"
    mod_dir.mkdir(parents=True)
    for name in ["a.py", "b.py", "c.py", "zz_turnover.py"]:
        (mod_dir / name).write_text(f"# {name}\n", encoding="utf-8")
    agent = AgentScopeConfig(
        name="estoque-guardian",
        owner_paths=["app/modules/estoque/**"],
        test_commands=TestCommandsConfig(unit="pytest"),
    )

    bundle = build_scope_context(
        tmp_path, agent, "./app/modules/estoque/zz_turnover.py", tmp_path, max_scope_files=2
    )

    assert list(bundle.scope_files) == [
        "app/modules/estoque/zz_turnover.py",
        "app/modules/estoque/a.py",
    ]


def test_module_files_are_found_in_subfolders(tmp_path: Path) -> None:
    # Path.glob("**") só devolve pastas antes do Python 3.13: o escopo ficava vazio.
    mod_dir = tmp_path / "app" / "modules" / "estoque"
    (mod_dir / "sub").mkdir(parents=True)
    (mod_dir / "a.py").write_text("# a\n", encoding="utf-8")
    (mod_dir / "sub" / "b.py").write_text("# b\n", encoding="utf-8")
    (mod_dir / "notes.txt").write_text("x\n", encoding="utf-8")
    (tmp_path / "app" / "other.py").write_text("# fora\n", encoding="utf-8")
    agent = AgentScopeConfig(
        name="estoque-guardian",
        owner_paths=["app/modules/estoque/**"],
        test_commands=TestCommandsConfig(unit="pytest"),
    )

    bundle = build_scope_context(tmp_path, agent, "app/modules/estoque/a.py", tmp_path)

    assert sorted(bundle.scope_files) == [
        "app/modules/estoque/a.py",
        "app/modules/estoque/sub/b.py",
    ]


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=teste", "-c", "user.email=teste@exemplo.test"]
    done = subprocess.run(
        ["git", "-C", str(repo), *identity, *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def test_context_comes_from_the_incident_commit_not_the_working_copy(tmp_path: Path) -> None:
    # A pasta já corrigida escondia o bug do modelo, e o patch (arquivo inteiro) levava
    # mudanças posteriores para o commit antigo.
    repo = tmp_path / "repo"
    module = repo / "app" / "estoque"
    module.mkdir(parents=True)
    (module / "service.py").write_text("VERSAO = 'com o bug'\n", encoding="utf-8")
    (module / "antigo.py").write_text("# existia no commit\n", encoding="utf-8")
    (repo / "contrato.py").write_text("def antes(): ...\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "com o bug")
    commit = _git(repo, "rev-parse", "HEAD")

    (module / "service.py").write_text("VERSAO = 'corrigida'\n", encoding="utf-8")
    (module / "antigo.py").unlink()
    (module / "novo.py").write_text("# criado depois\n", encoding="utf-8")
    (repo / "contrato.py").write_text("def depois(): ...\n", encoding="utf-8")
    agent = AgentScopeConfig(
        name="estoque",
        owner_paths=["app/estoque/**"],
        read_only_context=["contrato.py"],
        test_commands=TestCommandsConfig(unit="pytest"),
    )

    bundle = build_scope_context(
        repo, agent, "app/estoque/service.py", tmp_path, commit_sha=commit
    )

    assert bundle.culprit_code == "VERSAO = 'com o bug'\n"
    assert list(bundle.scope_files) == ["app/estoque/service.py", "app/estoque/antigo.py"]
    assert "antes" in bundle.read_only_signatures["contrato.py"]


def test_unknown_commit_stops_before_the_model(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    agent = AgentScopeConfig(
        name="estoque", owner_paths=["app/**"], test_commands=TestCommandsConfig(unit="pytest")
    )
    with pytest.raises(ValueError, match="commit do incidente"):
        build_scope_context(tmp_path, agent, "app/a.py", tmp_path, commit_sha="a1b2c3d4e5f6")
