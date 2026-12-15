# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import ast
from collections.abc import Callable
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path

from repromend.daemon.git_repo import list_files, read_file, resolve_commit
from repromend.schemas.config import AgentScopeConfig, ScopeFileConfig


@dataclass
class ScopeContextBundle:
    agent: AgentScopeConfig
    culprit_code: str
    scope_files: dict[str, str]
    read_only_signatures: dict[str, str]
    module_memory: str


def normalize_repo_path(raw_path: str) -> str:
    """Normaliza um caminho relativo ao repositório para comparar com `owner_paths`.

    Remove apenas o prefixo literal `./` (nunca caracteres soltos: `.github/` continua
    `.github/` e `../x` continua `../x`, para o guardrail de path traversal enxergar).
    """
    normalized = raw_path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def is_safe_repo_path(raw_path: str) -> bool:
    """Caminho relativo que fica dentro do repositório: sem "..", raiz nem unidade.

    O `fnmatch` aceita ".." dentro de "**": "app/estoque/../../../../etc/x" casava com
    "app/estoque/**", e o arquivo do host ia para o prompt e para o painel.
    """
    normalized = normalize_repo_path(raw_path)
    if not normalized or normalized.startswith("/") or ":" in normalized.split("/", 1)[0]:
        return False
    return ".." not in normalized.split("/")


def match_agent_for_file(
    culprit_file: str,
    config: ScopeFileConfig,
) -> AgentScopeConfig | None:
    if not is_safe_repo_path(culprit_file):
        return None
    normalized = normalize_repo_path(culprit_file)
    for agent in config.agents:
        if any(fnmatch(normalized, pattern) for pattern in agent.owner_paths):
            return agent
    return None


def extract_public_signatures(source: str) -> str:
    """Extrai apenas assinaturas de classes/funções e imports para economizar tokens."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source[:2000]

    lines: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            lines.append(ast.unparse(node))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            args = ast.unparse(node.args)
            ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
            lines.append(f"{prefix} {node.name}({args}){ret}: ...")
        elif isinstance(node, ast.ClassDef):
            bases = ", ".join(ast.unparse(b) for b in node.bases)
            header = f"class {node.name}({bases}):" if bases else f"class {node.name}:"
            lines.append(header)
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    prefix = "async def" if isinstance(item, ast.AsyncFunctionDef) else "def"
                    args = ast.unparse(item.args)
                    ret = f" -> {ast.unparse(item.returns)}" if item.returns else ""
                    lines.append(f"    {prefix} {item.name}({args}){ret}: ...")
    return "\n".join(lines)


def memory_file_for(state_dir: Path, agent_name: str) -> Path:
    return state_dir / "memory" / f"{agent_name}.md"


def _python_files_matching(repo_root: Path, pattern: str) -> list[Path]:
    """Arquivos .py do repositório que casam com o padrão, na mesma regra (fnmatch) usada
    para rotear o evento ao agente.

    Não usa Path.glob: antes do Python 3.13, "**" no glob só devolve pastas, e o agente
    ficava sem os arquivos do módulo.
    """
    parts = normalize_repo_path(pattern).split("/")
    fixed: list[str] = []
    for part in parts:
        if any(ch in part for ch in "*?["):
            break
        fixed.append(part)
    base = repo_root.joinpath(*fixed) if fixed else repo_root
    if base.is_file():
        return [base] if base.suffix == ".py" else []
    if not base.is_dir():
        return []
    matches = [
        path
        for path in base.rglob("*.py")
        if path.is_file() and fnmatch(path.relative_to(repo_root).as_posix(), pattern)
    ]
    return sorted(matches)


def _worktree_reader(repo_root: Path) -> Callable[[str], str | None]:
    root = repo_root.resolve()

    def read(path: str) -> str | None:
        # resolve() segue links simbólicos: só se lê o que fica dentro do repositório.
        target = (repo_root / path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return None
        return target.read_text(encoding="utf-8", errors="replace")

    return read


def _commit_reader(
    repo_root: Path, commit: str, files: list[str]
) -> Callable[[str], str | None]:
    known = set(files)

    def read(path: str) -> str | None:
        content = read_file(repo_root, commit, path) if path in known else None
        return None if content is None else content.replace("\r\n", "\n")

    return read


def build_scope_context(
    repo_root: Path,
    agent: AgentScopeConfig,
    culprit_file: str,
    state_dir: Path,
    max_scope_files: int = 8,
    commit_sha: str | None = None,
) -> ScopeContextBundle:
    """Monta o contexto do agente. A memória vem de `state_dir/memory/<agente>.md`, fora do
    repositório alvo (que pode estar montado somente leitura).

    Com `commit_sha`, o código sai desse commit, o mesmo que a sandbox usa. Lendo a pasta de
    trabalho, que já pode ter andado, o modelo não vê o bug, e o patch (que traz o arquivo
    inteiro) leva mudanças alheias para o commit antigo. Levanta ValueError quando o commit
    não está no repositório.
    """
    if commit_sha is None:
        read = _worktree_reader(repo_root)

        def matching(pattern: str) -> list[str]:
            found = _python_files_matching(repo_root, pattern)
            return [path.relative_to(repo_root).as_posix() for path in found]
    else:
        commit = resolve_commit(repo_root, commit_sha, "commit do incidente")
        files = list_files(repo_root, commit)
        read = _commit_reader(repo_root, commit, files)

        def matching(pattern: str) -> list[str]:
            wanted = normalize_repo_path(pattern)
            return sorted(f for f in files if f.endswith(".py") and fnmatch(f, wanted))

    # O caminho vem do evento: só se lê o que fica dentro do repositório.
    culprit_rel = normalize_repo_path(culprit_file)
    culprit_code = (read(culprit_rel) or "") if is_safe_repo_path(culprit_file) else ""

    scope_files: dict[str, str] = {}
    # O arquivo culpado entra sempre e primeiro: sem ele o LLM não vê o código que quebrou
    # (antes, num módulo com mais de `max_scope_files` arquivos, a ordem alfabética o deixava
    # de fora).
    if culprit_code and any(fnmatch(culprit_rel, pattern) for pattern in agent.owner_paths):
        scope_files[culprit_rel] = culprit_code
    for pattern in agent.owner_paths:
        for path in matching(pattern):
            if len(scope_files) >= max_scope_files:
                break
            if path not in scope_files and (content := read(path)) is not None:
                scope_files[path] = content

    read_only_signatures: dict[str, str] = {}
    for rel_path in agent.read_only_context:
        source = read(normalize_repo_path(rel_path))
        if source is not None:
            read_only_signatures[rel_path] = extract_public_signatures(source)

    memory_file = memory_file_for(state_dir, agent.name)
    module_memory = (
        memory_file.read_text(encoding="utf-8", errors="replace")
        if memory_file.is_file()
        else ""
    )

    return ScopeContextBundle(
        agent=agent,
        culprit_code=culprit_code,
        scope_files=scope_files,
        read_only_signatures=read_only_signatures,
        module_memory=module_memory,
    )
