# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Contrato do modo proativo (Etapa 1): o que entra (as mudanças de um PR, por agente) e o
que sai (o relatório com o que foi provado na sandbox).

Quem recebe o PR (webhook, `audit-pr`) monta um `PRChangeSet` por agente e chama
`repromend.daemon.proactive.auditor.audit_changeset`; quem publica (comentário no PR,
saída da CLI) só lê o `ProactiveReport`.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ProactiveConfig(BaseModel):
    """Bloco `proactive:` de cada agente no agent-scope.yaml. Desligado por padrão."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    trigger_on_pr: bool = True
    run_mutation_testing: bool = False
    max_edge_tests_per_pr: int = Field(default=5, ge=1, le=20)
    # True: o check do PR falha quando um teste prova um bug. False: só comenta.
    fail_check_on_bug_found: bool = False


class ChangedFile(BaseModel):
    path: str = Field(description="Caminho relativo à raiz do repositório, com /")
    status: Literal["added", "modified", "removed", "renamed"]
    previous_path: str | None = Field(default=None, description="Só em renamed")
    patch: str = Field(description="Diff unificado só deste arquivo (pode vir truncado)")
    changed_lines: list[int] = Field(
        default_factory=list, description="Linhas adicionadas ou alteradas, na versão nova"
    )


class PRChangeSet(BaseModel):
    """As mudanças de um PR que caem no owner_paths de um agente."""

    agent_name: str
    base_sha: str
    head_sha: str
    repo: str | None = Field(default=None, description="owner/nome no GitHub, se houver")
    pr_number: int | None = None
    title: str = ""
    files: list[ChangedFile] = Field(default_factory=list)


class ProactiveFinding(BaseModel):
    """Um problema provado: só entra no relatório o que falhou num teste na sandbox."""

    kind: Literal["invariant", "edge_case", "mutant"]
    title: str
    file: str
    function: str | None = None
    test_path: str | None = None
    test_code: str | None = None
    evidence: str = Field(description="Trecho da saída da sandbox que prova a falha")
    invariant: str | None = Field(default=None, description="Regra da memória que foi quebrada")


class ProactiveReport(BaseModel):
    agent_name: str
    base_sha: str
    head_sha: str
    pr_number: int | None = None
    status: Literal["clean", "findings", "skipped", "error"]
    summary: str
    findings: list[ProactiveFinding] = Field(default_factory=list)
    tests_tried: int = 0
    tests_discarded: int = Field(
        default=0, description="Testes que não rodaram (sintaxe, setup): nunca viram achado"
    )
    duration_seconds: float = 0.0
