# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""Mantém a pasta de estado fora do Git.

Sem `REPROMEND_STATE_DIR`, ela nasce dentro da pasta em que o comando rodou, quase sempre o
repositório da aplicação. Guarda as chaves salvas no painel e os dados dos incidentes: um
`git add .` levaria tudo para o próximo commit.
"""

import logging
import subprocess
from contextlib import suppress
from pathlib import Path

logger = logging.getLogger("repromend.daemon")

GITIGNORE = """\
# Criado pelo ReproMend: aqui ficam chaves salvas no painel e dados de incidentes.
*
"""
GIT_TIMEOUT_SECONDS = 5
_OWN_ENTRIES = {
    "events",
    "outcomes",
    "progress",
    "llm",
    "pr_drafts",
    "memory",
    "proactive",
    "settings.json",
    "settings.tmp",
    # A memória das aplicações (workspace.py), quando o estado é o ~/.repromend.
    "apps.json",
}


def _is_ours(entry: Path) -> bool:
    name = entry.name
    return name in _OWN_ENTRIES or name.startswith("state.db") or name.endswith(".log")


def protect_state_dir(state_dir: Path) -> None:
    """Cria a pasta de estado com um `.gitignore` que ignora tudo dentro dela.

    Um `.gitignore` que já existe fica como está. E uma pasta com arquivos de outra origem
    (REPROMEND_STATE_DIR apontando para a raiz do projeto, por exemplo) não recebe o arquivo:
    o `*` esconderia do Git o trabalho da pessoa.
    """
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        if not all(_is_ours(entry) for entry in state_dir.iterdir()):
            return
        # "x" falha se o arquivo já existe, mesmo criado agora por outro processo.
        with (
            suppress(FileExistsError),
            (state_dir / ".gitignore").open("x", encoding="utf-8", newline="\n") as fh,
        ):
            fh.write(GITIGNORE)
    except OSError as exc:
        logger.warning("Não foi possível criar o .gitignore da pasta de estado: %s", exc)


def _git(state_dir: Path, *args: str) -> int | None:
    """Código de saída do Git, ou None se ele não está instalado ou não respondeu."""
    try:
        return subprocess.run(
            ["git", "-C", str(state_dir), *args],
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        ).returncode
    except (OSError, subprocess.SubprocessError):
        return None


def state_problem(state_dir: Path) -> dict[str, str] | None:
    """Avisa quando o Git levaria o `settings.json`, com as chaves, no próximo commit."""
    folder = state_dir.resolve()
    # 0: ignorado. 1: rastreado ou não ignorado. 128: fora de um repositório Git.
    if _git(folder, "check-ignore", "--quiet", "settings.json") != 1:
        return None
    if _git(folder, "ls-files", "--error-unmatch", "settings.json") == 0:
        return {
            "message": f"O Git está rastreando as chaves salvas no painel: "
            f"{folder / 'settings.json'}",
            "action": (
                f'Rode git -C "{folder}" rm --cached settings.json e faça um commit: o arquivo '
                "continua no disco. Se uma chave já entrou em algum commit, troque-a no provedor."
            ),
        }
    return {
        "message": f"O Git não ignora a pasta que guarda as chaves do painel: {folder}",
        "action": (
            "Acrescente settings.json e os demais arquivos do ReproMend ao .gitignore, ou use "
            "em REPROMEND_STATE_DIR uma pasta só para ele. Antes disso, um git add . levaria "
            "as chaves."
        ),
    }
