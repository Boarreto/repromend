# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Leitura do repositório da aplicação num commit, sem tocar na pasta de trabalho."""

import re
import subprocess
from pathlib import Path

GIT_TIMEOUT_SECONDS = 60

# Ref ou SHA do git aceita na linha de comando: começa por alfanumérico (nunca "-"),
# sem espaços, sem ".." (para não alterar o intervalo base...head) e com tamanho limitado.
_GIT_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/~^-]{0,199}")


def validate_git_ref(ref: str, label: str = "ref") -> str:
    """Garante que uma ref ou SHA não seja interpretada como opção ou intervalo pelo git."""
    if not isinstance(ref, str) or not ref or ref.startswith("-"):
        raise ValueError(f"{label} inválido: {ref!r}")
    if ".." in ref or not _GIT_REF.fullmatch(ref):
        raise ValueError(f"{label} inválido: {ref!r}")
    return ref


def resolve_commit(repo_root: Path, ref: str, label: str) -> str:
    validate_git_ref(ref, label)
    result = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=GIT_TIMEOUT_SECONDS,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"referência não encontrada: {ref}"
        raise ValueError(f"Não foi possível resolver {label} ({ref!r}): {detail}")
    return result.stdout.strip()


def list_files(repo_root: Path, commit: str) -> list[str]:
    """Arquivos comuns do commit. Links simbólicos e submódulos ficam de fora."""
    result = subprocess.run(
        ["git", "-C", str(repo_root), "ls-tree", "-r", "-z", "--full-tree", commit],
        capture_output=True,
        timeout=GIT_TIMEOUT_SECONDS,
        check=True,
    )
    entries = result.stdout.decode("utf-8", errors="replace").split("\0")
    # Cada entrada: "<modo> <tipo> <sha>\t<caminho>"; 100644 e 100755 são arquivos comuns.
    return [entry.split("\t", 1)[1] for entry in entries if entry.startswith("100")]


def read_file(repo_root: Path, commit: str, path: str) -> str | None:
    """Conteúdo de `path` em `commit`, ou None quando o arquivo não existia."""
    result = subprocess.run(
        ["git", "-C", str(repo_root), "show", f"{commit}:{path}"],
        capture_output=True,
        timeout=GIT_TIMEOUT_SECONDS,
        check=False,
    )
    return result.stdout.decode("utf-8", errors="replace") if result.returncode == 0 else None
