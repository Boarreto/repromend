# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Extração do diff de um Pull Request agrupado por agente do `agent-scope.yaml`."""

import re
import subprocess
from pathlib import Path
from typing import Literal

from repromend.daemon.scope.ast_mapper import (
    is_safe_repo_path,
    match_agent_for_file,
    normalize_repo_path,
)
from repromend.schemas.config import ScopeFileConfig
from repromend.schemas.proactive import ChangedFile, PRChangeSet

MAX_PATCH_CHARS = 20_000
PATCH_TRUNCATED_NOTICE = "\n... [patch truncado em 20000 caracteres]"
GIT_TIMEOUT_SECONDS = 60

# Ref ou SHA do git aceita na linha de comando: começa por alfanumérico (nunca "-"),
# sem espaços, sem ".." (para não alterar o intervalo base...head) e com tamanho limitado.
_GIT_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/~^-]{0,199}")
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3}|[abfnrtv\\\"])")
_SIMPLE_ESCAPES = {
    "a": b"\a",
    "b": b"\b",
    "f": b"\f",
    "n": b"\n",
    "r": b"\r",
    "t": b"\t",
    "v": b"\v",
    "\\": b"\\",
    '"': b'"',
}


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


def _unquote_git_path(raw: str) -> str:
    """Desfaz o formato entre aspas do git (escapes C e bytes octais UTF-8)."""
    value = raw.rstrip("\r\n")
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        inner = value[1:-1]
        out = bytearray()
        pos = 0
        for match in _OCTAL_ESCAPE.finditer(inner):
            out.extend(inner[pos : match.start()].encode("utf-8"))
            token = match.group(1)
            if token in _SIMPLE_ESCAPES:
                out.extend(_SIMPLE_ESCAPES[token])
            else:
                out.append(int(token, 8))
            pos = match.end()
        out.extend(inner[pos:].encode("utf-8"))
        return out.decode("utf-8", errors="replace")
    return value


def _strip_diff_prefix(path: str, prefix: str) -> str:
    return path[len(prefix) :] if path.startswith(prefix) else path


def _parse_diff_git_header(line: str) -> tuple[str, str]:
    """Extrai os caminhos antigo e novo do cabeçalho `diff --git a/... b/...`."""
    rest = line[len("diff --git ") :].strip()
    tokens: list[str] = []
    idx = 0
    length = len(rest)
    while idx < length and len(tokens) < 2:
        while idx < length and rest[idx] == " ":
            idx += 1
        if idx >= length:
            break
        if rest[idx] == '"':
            end = idx + 1
            while end < length:
                if rest[end] == "\\" and end + 1 < length:
                    end += 2
                    continue
                if rest[end] == '"':
                    end += 1
                    break
                end += 1
            tokens.append(_unquote_git_path(rest[idx:end]))
            idx = end
        else:
            # Sem aspas e podendo conter espaços no nome: o segundo lado começa com ` b/`.
            if len(tokens) == 0:
                sep = rest.find(" b/", idx)
                if sep != -1:
                    tokens.append(rest[idx:sep])
                    idx = sep + 1
                    continue
                sep_quoted = rest.find(' "b/', idx)
                if sep_quoted != -1:
                    tokens.append(rest[idx:sep_quoted])
                    idx = sep_quoted + 1
                    continue
            tokens.append(rest[idx:])
            idx = length
    old_raw = tokens[0] if tokens else ""
    new_raw = tokens[1] if len(tokens) > 1 else old_raw
    return _strip_diff_prefix(old_raw, "a/"), _strip_diff_prefix(new_raw, "b/")


def _truncate_patch(raw_patch: str) -> str:
    if len(raw_patch) <= MAX_PATCH_CHARS:
        return raw_patch
    cut = MAX_PATCH_CHARS - len(PATCH_TRUNCATED_NOTICE)
    return raw_patch[:cut] + PATCH_TRUNCATED_NOTICE


def _split_file_blocks(diff_text: str) -> list[list[str]]:
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            if current:
                blocks.append(current)
            current = [line]
        elif current:
            current.append(line)
    if current:
        blocks.append(current)
    return blocks


def _parse_file_block(lines: list[str]) -> ChangedFile | None:
    header_old, header_new = _parse_diff_git_header(lines[0])
    is_added = False
    is_removed = False
    rename_from: str | None = None
    rename_to: str | None = None
    minus_path: str | None = None
    plus_path: str | None = None
    changed_lines: list[int] = []

    in_hunk = False
    new_line = 0
    for line in lines[1:]:
        hunk_match = _HUNK_HEADER.match(line)
        if hunk_match:
            in_hunk = True
            new_line = int(hunk_match.group(1))
            continue

        if in_hunk:
            if line.startswith("+"):
                changed_lines.append(new_line)
                new_line += 1
            elif line.startswith(" "):
                new_line += 1
            # Linhas removidas ("-") e "\ No newline at end of file" não avançam o novo arquivo.
            continue

        if line.startswith("new file mode "):
            is_added = True
        elif line.startswith("deleted file mode "):
            is_removed = True
        elif line.startswith("rename from "):
            rename_from = _unquote_git_path(line[len("rename from ") :])
        elif line.startswith("rename to "):
            rename_to = _unquote_git_path(line[len("rename to ") :])
        elif line.startswith("--- "):
            raw = line[4:].rstrip("\t")
            if raw != "/dev/null":
                minus_path = _strip_diff_prefix(_unquote_git_path(raw), "a/")
        elif line.startswith("+++ "):
            raw = line[4:].rstrip("\t")
            if raw == "/dev/null":
                is_removed = True
            else:
                plus_path = _strip_diff_prefix(_unquote_git_path(raw), "b/")

    status: Literal["added", "modified", "removed", "renamed"]
    previous_path: str | None = None
    if rename_from is not None and rename_to is not None:
        status = "renamed"
        previous_path = normalize_repo_path(rename_from)
        path = normalize_repo_path(rename_to)
    elif is_added:
        status = "added"
        path = normalize_repo_path(plus_path or header_new)
    elif is_removed:
        status = "removed"
        path = normalize_repo_path(minus_path or header_old)
    else:
        status = "modified"
        path = normalize_repo_path(plus_path or header_new or minus_path or header_old)

    if not is_safe_repo_path(path):
        return None
    if previous_path is not None and not is_safe_repo_path(previous_path):
        return None

    return ChangedFile(
        path=path,
        status=status,
        previous_path=previous_path,
        patch=_truncate_patch("\n".join(lines)),
        changed_lines=changed_lines,
    )


def parse_unified_diff(diff_text: str) -> list[ChangedFile]:
    """Separa a saída de `git diff --unified=3` em um `ChangedFile` por arquivo seguro."""
    parsed: list[ChangedFile] = []
    for block in _split_file_blocks(diff_text):
        item = _parse_file_block(block)
        if item is not None:
            parsed.append(item)
    return parsed


def collect_changesets(
    repo_path: str | Path,
    base: str,
    head: str,
    config: ScopeFileConfig,
    *,
    repo: str | None = None,
    pr_number: int | None = None,
    title: str = "",
) -> list[PRChangeSet]:
    """Extrai o diff `base...head` e agrupa arquivos seguros por agente com modo proativo ativo."""
    repo_root = Path(repo_path).resolve()
    base_sha = resolve_commit(repo_root, base, "base")
    head_sha = resolve_commit(repo_root, head, "head")

    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "-c",
            "core.quotepath=false",
            "diff",
            "--unified=3",
            "--no-color",
            "--no-ext-diff",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "-M",
            f"{base_sha}...{head_sha}",
            "--",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=GIT_TIMEOUT_SECONDS,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"código de saída {result.returncode}"
        raise RuntimeError(f"git diff falhou para {base}...{head}: {detail}")

    files_by_agent: dict[str, list[ChangedFile]] = {}
    for changed in parse_unified_diff(result.stdout):
        agent = match_agent_for_file(changed.path, config)
        if agent is None or not agent.proactive.enabled:
            continue
        files_by_agent.setdefault(agent.name, []).append(changed)

    return [
        PRChangeSet(
            agent_name=agent.name,
            base_sha=base_sha,
            head_sha=head_sha,
            repo=repo,
            pr_number=pr_number,
            title=title,
            files=files_by_agent[agent.name],
        )
        for agent in config.agents
        if agent.name in files_by_agent
    ]
