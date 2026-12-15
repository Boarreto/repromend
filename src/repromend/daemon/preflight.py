# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""Confere se o daemon aponta para uma aplicação que ele consegue corrigir.

Sem as variáveis, o daemon usa o caminho de dentro de um container e sobe mesmo assim: o
painel abre vazio, como se a configuração tivesse sumido, e nada diz o porquê.
"""

from pathlib import Path

import yaml

from repromend.schemas.config import load_scope_config

SCOPE_ERRORS = (OSError, ValueError, yaml.YAMLError)


def repo_problem(repo_path: Path, scope_file: Path) -> dict[str, str] | None:
    """O primeiro problema encontrado e o que fazer, ou None se está tudo certo."""
    if not repo_path.is_dir():
        return {
            "message": f"A pasta do repositório não existe: {repo_path}",
            "action": (
                "Pare o daemon e rode repromend serve --repo com a pasta da sua aplicação. "
                "Nas próximas vezes, repromend serve já usa a mesma. Em container, defina "
                "REPROMEND_REPO_PATH."
            ),
        }
    if not (repo_path / ".git").exists():
        return {
            "message": f"A pasta não é a raiz de um repositório Git: {repo_path}",
            "action": (
                "A sandbox clona o repositório para testar a correção. Aponte "
                "repromend serve --repo para a raiz dele, ou rode git init e faça um commit."
            ),
        }
    if not scope_file.is_file():
        return {
            "message": f"Falta o agent-scope.yaml: {scope_file}",
            "action": "Rode repromend init na raiz da aplicação e ajuste os agentes.",
        }
    try:
        load_scope_config(scope_file)
    except SCOPE_ERRORS:
        return {
            "message": f"O agent-scope.yaml tem um erro: {scope_file}",
            "action": "Rode repromend validate-config na raiz da aplicação para ver qual é.",
        }
    return None
