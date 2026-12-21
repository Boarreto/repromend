# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Diff da correção para o painel: o arquivo no commit do erro contra o arquivo corrigido.

O resultado do ciclo guarda o conteúdo inteiro de cada arquivo. Aqui saem só as linhas que
mudaram, com o número de cada lado e um pouco de contexto.
"""

from difflib import SequenceMatcher, unified_diff
from pathlib import Path
from typing import Any

from repromend.daemon.git_repo import read_file, resolve_commit
from repromend.daemon.scope.ast_mapper import is_safe_repo_path, normalize_repo_path

CONTEXT_LINES = 3


def _lines(content: str) -> list[str]:
    # Não é splitlines(): ele também quebra em \f e \x85, e o número da linha sairia errado.
    lines = content.replace("\r\n", "\n").split("\n")
    return lines[:-1] if lines[-1] == "" else lines


def diff_hunks(before: str, after: str) -> list[list[dict[str, Any]]]:
    """Trechos alterados. Cada linha traz o tipo, o número antes e depois, e o texto."""
    old, new = _lines(before), _lines(after)
    hunks: list[list[dict[str, Any]]] = []
    matcher = SequenceMatcher(None, old, new, autojunk=False)
    for group in matcher.get_grouped_opcodes(CONTEXT_LINES):
        lines: list[dict[str, Any]] = []
        for tag, old_start, old_end, new_start, new_end in group:
            if tag == "equal":
                for offset, text in enumerate(old[old_start:old_end]):
                    lines.append(
                        {
                            "type": "same",
                            "old": old_start + offset + 1,
                            "new": new_start + offset + 1,
                            "text": text,
                        }
                    )
                continue
            for number, text in enumerate(old[old_start:old_end], old_start + 1):
                lines.append({"type": "del", "old": number, "new": None, "text": text})
            for number, text in enumerate(new[new_start:new_end], new_start + 1):
                lines.append({"type": "add", "old": None, "new": number, "text": text})
        hunks.append(lines)
    return hunks


def patch_diff(
    repo_path: Path, commit_sha: str, patches: dict[str, str], test_path: str | None = None
) -> dict[str, Any]:
    """Diff de cada arquivo da correção contra `commit_sha`; o teste de regressão vem por último.

    Levanta ValueError quando o commit não está no repositório.
    """
    commit = resolve_commit(repo_path, commit_sha, "commit do incidente")
    files: list[dict[str, Any]] = []
    for raw_path, content in sorted(patches.items(), key=lambda item: (item[0] == test_path, item)):
        if not is_safe_repo_path(raw_path):
            continue
        path = normalize_repo_path(raw_path)
        before = read_file(repo_path, commit, path)
        hunks = diff_hunks(before or "", content)
        kinds = [line["type"] for hunk in hunks for line in hunk]
        files.append(
            {
                "path": path,
                "is_new": before is None,
                "is_test": raw_path == test_path,
                "added": kinds.count("add"),
                "removed": kinds.count("del"),
                "hunks": hunks,
            }
        )
    return {"commit": commit, "files": files}


def unified_patch(
    repo_path: Path, commit_sha: str, patches: dict[str, str], test_path: str | None = None
) -> str:
    """Gera um patch unificado (`git apply`) da correção contra `commit_sha`.

    Arquivos de produção vêm antes do teste de regressão, na mesma ordem de `patch_diff`.
    Levanta ValueError quando o commit não está no repositório.
    """
    commit = resolve_commit(repo_path, commit_sha, "commit do incidente")
    chunks: list[str] = []
    for raw_path, content in sorted(patches.items(), key=lambda item: (item[0] == test_path, item)):
        if not is_safe_repo_path(raw_path):
            continue
        path = normalize_repo_path(raw_path)
        before = read_file(repo_path, commit, path)
        is_new = before is None
        old_lines = _lines(before or "")
        new_lines = _lines(content)
        if not is_new and old_lines == new_lines:
            continue
        fromfile = "/dev/null" if is_new else f"a/{path}"
        tofile = f"b/{path}"
        diff_lines = list(
            unified_diff(
                old_lines,
                new_lines,
                fromfile=fromfile,
                tofile=tofile,
                n=CONTEXT_LINES,
                lineterm="",
            )
        )
        if not diff_lines:
            continue
        header = [f"diff --git a/{path} b/{path}"]
        if is_new:
            header.append("new file mode 100644")
        chunks.append("\n".join([*header, *diff_lines]))
    return ("\n".join(chunks) + "\n") if chunks else ""
