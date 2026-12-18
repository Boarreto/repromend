# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Ponto de entrada do núcleo do modo proativo: um `PRChangeSet` entra, um
`ProactiveReport` sai, só com o que foi provado na sandbox."""

import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from repromend.daemon.orchestrator.loop import HealingOrchestrator
from repromend.daemon.proactive.edge_case_gen import EdgeCaseProber
from repromend.daemon.proactive.pr_analyzer import (
    MAX_FILE_CHARS,
    ProactiveProposal,
    build_prompt,
)
from repromend.daemon.sandbox.runner import SandboxRunner
from repromend.daemon.scope.ast_mapper import is_safe_repo_path, memory_file_for
from repromend.schemas.config import AgentScopeConfig, SandboxConfig
from repromend.schemas.proactive import PRChangeSet, ProactiveReport

ProgressCallback = Callable[[str, dict[str, Any]], None]

# SHA ou nome de ref. Nunca começa com "-": viraria opção do git.
_REV = re.compile(r"[0-9A-Za-z][0-9A-Za-z._/-]{0,199}")
GIT_TIMEOUT_SECONDS = 30


def _git_show(repo_path: Path, rev: str, path: str) -> str | None:
    """Conteúdo de `path` na revisão `rev`, ou None se não existe nela."""
    try:
        done = subprocess.run(
            ["git", "-C", str(repo_path), "show", f"{rev}:{path}"],
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None
    if done.returncode != 0:
        return None
    return done.stdout.decode("utf-8", errors="replace")[: MAX_FILE_CHARS * 2]


def _exchange_id(changeset: PRChangeSet) -> str:
    agent = re.sub(r"[^A-Za-z0-9_-]", "_", changeset.agent_name)[:60]
    return f"proactive-{changeset.head_sha[:12]}-{agent}"


def audit_changeset(
    changeset: PRChangeSet,
    agent: AgentScopeConfig,
    sandbox: SandboxConfig,
    *,
    repo_path: Path,
    state_dir: Path,
    model: str,
    progress: ProgressCallback | None = None,
    runner: SandboxRunner | None = None,
    orchestrator: HealingOrchestrator | None = None,
) -> ProactiveReport:
    """Analisa as mudanças com a memória do agente, gera testes de borda, roda na sandbox
    no `head_sha` e devolve só o que foi provado.

    `runner` e `orchestrator` existem para os testes e para quem já tem um orquestrador
    configurado (chave, servidor, novas tentativas); sem eles, usa os padrões.
    """
    started = time.monotonic()

    def report(status: str, summary: str, **extra: Any) -> ProactiveReport:
        return ProactiveReport(
            agent_name=changeset.agent_name,
            base_sha=changeset.base_sha,
            head_sha=changeset.head_sha,
            pr_number=changeset.pr_number,
            status=status,  # type: ignore[arg-type]
            summary=summary,
            duration_seconds=round(time.monotonic() - started, 2),
            **extra,
        )

    def say(step: str, **data: Any) -> None:
        if progress is not None:
            progress(step, data)

    for rev in (changeset.base_sha, changeset.head_sha):
        if not _REV.fullmatch(rev):
            return report("error", f"Revisão inválida: {rev!r}")
    if agent.name != changeset.agent_name:
        return report("error", "O changeset é de outro agente")
    if not agent.proactive.enabled:
        return report("skipped", "Modo proativo desligado para este agente")

    files = [f for f in changeset.files if f.status != "removed" and is_safe_repo_path(f.path)]
    python_files = [f for f in files if f.path.endswith(".py")]
    if not python_files:
        return report("skipped", "O PR não muda código Python deste agente")

    say("proactive_started", agent=agent.name, files=[f.path for f in python_files])
    sources = {
        f.path: content
        for f in python_files
        if (content := _git_show(repo_path, changeset.head_sha, f.path)) is not None
    }
    memory_file = memory_file_for(state_dir, agent.name)
    memory = (
        memory_file.read_text(encoding="utf-8", errors="replace") if memory_file.is_file() else ""
    )

    runner = runner or SandboxRunner(repo_path)
    orchestrator = orchestrator or HealingOrchestrator(
        model=model, runner=runner, state_dir=state_dir, progress=progress
    )
    nonce = orchestrator.start_exchange(_exchange_id(changeset))
    max_tests = agent.proactive.max_edge_tests_per_pr
    prompt = build_prompt(
        changeset.model_copy(update={"files": python_files}),
        agent,
        sources,
        memory,
        nonce,
        max_tests,
    )
    proposal = orchestrator.ask(prompt, ProactiveProposal)
    # O modelo pode mandar mais do que o teto, ou testes de arquivos fora do PR.
    in_pr = {f.path for f in python_files}
    candidates = [c for c in proposal.candidates if c.file in in_pr][:max_tests]
    say("proactive_proposed", tests=len(candidates))
    if not candidates:
        return report("clean", "O modelo não viu risco que valesse um teste neste PR.")

    prober = EdgeCaseProber(runner, progress)
    try:
        probed = prober.probe(
            candidates,
            agent,
            sandbox,
            base_sha=changeset.base_sha,
            head_sha=changeset.head_sha,
            added_files={f.path for f in python_files if f.status == "added"},
        )
    except RuntimeError as exc:
        return report("error", str(exc), tests_tried=len(candidates))

    parts = [f"{probed.tried} teste(s) proposto(s)"]
    if probed.findings:
        parts.append(f"{len(probed.findings)} bug(s) provado(s) na sandbox")
    if probed.pre_existing:
        parts.append(f"{probed.pre_existing} já falhava(m) antes do PR (ignorado(s))")
    if probed.discarded:
        parts.append(f"{probed.discarded} descartado(s) por não rodar")
    if agent.proactive.run_mutation_testing:
        parts.append("mutation testing ainda não implementado")
    say("proactive_done", findings=len(probed.findings))
    return report(
        "findings" if probed.findings else "clean",
        "; ".join(parts) + ".",
        findings=probed.findings,
        tests_tried=probed.tried,
        tests_discarded=probed.discarded,
    )
