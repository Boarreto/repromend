# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Travas que valem para a suíte inteira."""

import os
from pathlib import Path

import litellm
import pytest

from repromend.daemon import workspace


@pytest.fixture(autouse=True)
def _no_real_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    # Um teste que chegue ao modelo de verdade faria chamada paga pela rede quando houver
    # chave no ambiente. Quem precisa do modelo troca `completion` por um dublê.
    def _blocked(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("Teste tentou chamar o modelo de verdade; use um dublê.")

    monkeypatch.setattr(litellm, "completion", _blocked)


@pytest.fixture(autouse=True)
def _isolated_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    # `serve` guarda a última aplicação na pasta da pessoa e define as duas variáveis no
    # processo: nenhum teste pode mexer nas de quem roda a suíte nem nas do teste seguinte.
    folder: Path = tmp_path_factory.mktemp("memoria")
    monkeypatch.setattr(workspace, "memory_file", lambda: folder / "apps.json")
    for name in (workspace.REPO_ENV, workspace.STATE_ENV):
        monkeypatch.setenv(name, os.getenv(name, ""))
        monkeypatch.delenv(name)
