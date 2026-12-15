# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""Qual é a aplicação e onde fica o estado dela.

Variáveis de ambiente valem só no terminal em que foram definidas. Quem abria outro e rodava
`repromend serve` via o painel vazio, como se o modelo e os incidentes tivessem sumido. Por
isso o daemon guarda, em `~/.repromend/apps.json`, as aplicações que já atendeu e a pasta de
estado de cada uma: só caminhos, nenhuma chave.
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

REPO_ENV = "REPROMEND_REPO_PATH"
STATE_ENV = "REPROMEND_STATE_DIR"
SCOPE_FILE_NAME = "agent-scope.yaml"
STATE_DIR_NAME = ".repromend"
# Caminho de dentro do container (ver Dockerfile e examples/erp).
CONTAINER_REPO = "/workspace/repo"

Source = Literal["opção", "ambiente", "pasta atual", "última vez", "padrão"]


@dataclass(frozen=True)
class Workspace:
    repo: Path
    state_dir: Path
    source: Source


@dataclass(frozen=True)
class _Memory:
    last: str | None
    apps: dict[str, str]


def memory_file() -> Path:
    return Path.home() / STATE_DIR_NAME / "apps.json"


def _load() -> _Memory:
    try:
        raw = json.loads(memory_file().read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        return _Memory(None, {})
    if not isinstance(raw, dict):
        return _Memory(None, {})
    last, apps = raw.get("last"), raw.get("apps")
    return _Memory(
        last if isinstance(last, str) else None,
        {k: v for k, v in apps.items() if isinstance(v, str)} if isinstance(apps, dict) else {},
    )


def remember(workspace: Workspace) -> None:
    """Guarda a aplicação para o próximo `repromend serve`. Sem permissão, segue sem guardar."""
    repo = str(workspace.repo)
    apps = {**_load().apps, repo: str(workspace.state_dir)}
    try:
        path = memory_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"last": repo, "apps": apps}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except (OSError, RuntimeError):
        return


def _find_repo(option: Path | None, memory: _Memory) -> tuple[Path, Source]:
    if option is not None:
        return option, "opção"
    from_env = (os.getenv(REPO_ENV) or "").strip()
    if from_env:
        return Path(from_env), "ambiente"
    if Path(SCOPE_FILE_NAME).is_file():
        return Path.cwd(), "pasta atual"
    if memory.last and Path(memory.last).is_dir():
        return Path(memory.last), "última vez"
    return Path(CONTAINER_REPO), "padrão"


def resolve_workspace(repo: Path | None = None, state_dir: Path | None = None) -> Workspace:
    """A aplicação e a pasta de estado: opção, ambiente, pasta atual e última vez, nesta ordem.

    O estado acompanha a aplicação. Trocar de uma para outra sem dizer a pasta não pode
    misturar as chaves e os incidentes das duas.
    """
    memory = _load()
    found, source = _find_repo(repo, memory)
    found = found.resolve()
    from_env = (os.getenv(STATE_ENV) or "").strip()
    if state_dir is not None:
        state = state_dir
    elif from_env:
        state = Path(from_env)
    elif str(found) in memory.apps:
        state = Path(memory.apps[str(found)])
    elif source in ("ambiente", "padrão"):
        # Como sempre foi para quem usa as variáveis: dentro da pasta do comando.
        state = Path(STATE_DIR_NAME)
    else:
        state = found / STATE_DIR_NAME
    return Workspace(found, state.resolve(), source)
