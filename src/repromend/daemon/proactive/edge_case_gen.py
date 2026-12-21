# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Roda os testes propostos na sandbox e separa o que é bug provado do que é ruído.

Regra do modo proativo: só vira achado o teste que falha na versão do PR por uma asserção
(ou pela exceção do código testado) e que passava antes dele. Um teste que não roda (erro
de sintaxe, import, fixture, chamada com argumentos errados) é descartado, e um que também
falha antes do PR diz mais sobre a expectativa do teste do que sobre o PR: também sai.
"""

import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Literal

from repromend.daemon.orchestrator.loop import has_assertion
from repromend.daemon.proactive.pr_analyzer import EdgeTestCandidate
from repromend.daemon.sandbox.runner import SandboxRunner
from repromend.schemas.config import AgentScopeConfig, SandboxConfig
from repromend.schemas.proactive import ProactiveFinding

Outcome = Literal["passed", "failed", "broken", "missing"]
ProgressCallback = Callable[[str, dict[str, Any]], None]

# Falhas que mostram que o TESTE está errado, não o código: o teste chama algo que não
# existe, com argumentos que a função não aceita, ou depende de fixture que não há.
_BROKEN_TEST = re.compile(
    r"\b(SyntaxError|IndentationError|ImportError|ModuleNotFoundError|NameError)\b"
    r"|fixture '[^']+' not found"
    r"|missing \d+ required (positional|keyword-only) argument"
    r"|got an unexpected keyword argument"
    r"|takes \d+ positional arguments? but \d+ (was|were) given"
    r"|module '[^']+' has no attribute"
)
_SUMMARY = re.compile(r"^(PASSED|FAILED|ERROR) (\S+?)(?:::\S+)?(?: - (.*))?$", re.MULTILINE)
_HEADER = re.compile(r"^_{3,} (.+?) _{3,}$", re.MULTILINE)
_SECTION = re.compile(r"^={3,}", re.MULTILINE)
_FRAME = re.compile(r"^(\S[^\n]*?\.py):\d+: in ", re.MULTILINE)
EVIDENCE_CHARS = 3_000


@dataclass
class ProbeRun:
    """Resultado de cada arquivo de teste numa rodada da sandbox."""

    outcomes: dict[str, Outcome] = field(default_factory=dict)
    output: str = ""
    setup_failed: bool = False


@dataclass
class ProbeResult:
    findings: list[ProactiveFinding] = field(default_factory=list)
    tried: int = 0
    discarded: int = 0
    pre_existing: int = 0


def probe_path(agent: AgentScopeConfig, index: int) -> str:
    """Caminho do teste candidato, dentro do repro_dir do agente."""
    folder = PurePosixPath(agent.test_commands.repro_dir)
    return (folder / f"test_proactive_{index:02d}.py").as_posix()


def failure_blocks(output: str) -> dict[str, list[str]]:
    """Blocos de falha do pytest (`____ test_x ____` até o próximo), pelo arquivo de teste.

    O arquivo é o do primeiro frame do bloco, com `/` (no Windows o pytest usa `\\`).
    """
    blocks: dict[str, list[str]] = {}
    parts = _HEADER.split(output.replace("\\", "/"))
    for body in parts[2::2]:
        body = _SECTION.split(body)[0].strip()
        frames = _FRAME.findall(body)
        if frames:
            blocks.setdefault(frames[0], []).append(body)
    return blocks


def _blocks_for(blocks: dict[str, list[str]], path: str) -> list[str]:
    return [b for file, found in blocks.items() if file.endswith(path) for b in found]


def _broken_block(block: str, path: str) -> bool:
    """O erro nasceu na linha do próprio teste e é de teste mal escrito (nome que não
    existe, argumentos errados). O mesmo NameError vindo de dentro do app é bug real."""
    errors = "\n".join(line for line in block.splitlines() if line.startswith("E "))
    frames = _FRAME.findall(block)
    return bool(_BROKEN_TEST.search(errors)) and bool(frames) and frames[-1].endswith(path)


def parse_outcomes(output: str, paths: list[str]) -> dict[str, Outcome]:
    """Situação de cada arquivo de teste numa rodada.

    O resumo `-rA` do pytest diz o que passou, falhou ou deu ERROR (coleta, fixture). Para
    separar bug de teste quebrado, vale o bloco da falha: a mensagem do resumo vem cortada
    pela largura do terminal. Ausente do resumo: `missing` (a rodada nem chegou nele).
    """
    seen: dict[str, list[tuple[str, str]]] = {path: [] for path in paths}
    for kind, path, message in _SUMMARY.findall(output):
        if path in seen:
            seen[path].append((kind, message or ""))
    blocks = failure_blocks(output)
    outcomes: dict[str, Outcome] = {}
    for path, lines in seen.items():
        kinds = {kind for kind, _ in lines}
        mine = _blocks_for(blocks, path)
        if not lines:
            outcomes[path] = "missing"
        elif "ERROR" in kinds:
            outcomes[path] = "broken"
        elif "FAILED" in kinds:
            broken = (
                any(_broken_block(b, path) for b in mine)
                if mine
                else any(_BROKEN_TEST.search(msg) for _, msg in lines)
            )
            outcomes[path] = "broken" if broken else "failed"
        else:
            outcomes[path] = "passed"
    return outcomes


def _failure_block(output: str, path: str) -> str:
    """O trecho da saída do pytest com a falha deste arquivo (a evidência do achado)."""
    mine = _blocks_for(failure_blocks(output), path)
    if mine:
        return "\n\n".join(mine)[:EVIDENCE_CHARS]
    lines = [line for line in output.splitlines() if path in line]
    return "\n".join(lines)[:EVIDENCE_CHARS] or output[-EVIDENCE_CHARS:]


class EdgeCaseProber:
    def __init__(self, runner: SandboxRunner, progress: ProgressCallback | None = None) -> None:
        self.runner = runner
        self._progress = progress

    def _report(self, step: str, **data: Any) -> None:
        if self._progress is not None:
            self._progress(step, data)

    def run(
        self,
        agent: AgentScopeConfig,
        sandbox: SandboxConfig,
        commit_sha: str,
        tests: dict[str, str],
        phase: Literal["head", "base"],
    ) -> ProbeRun:
        """Uma rodada da sandbox com todos os testes de uma vez.

        Sem lint, unitários nem contrato do projeto: aqui só interessa o resultado de cada
        teste candidato, e um lint vermelho no PR não pode esconder um bug provado.
        """
        paths = sorted(tests)
        # Sem --continue-on-collection-errors, um teste que não importa interrompe a rodada
        # inteira e os outros candidatos nem rodam.
        command = (
            "pytest -rA -q --tb=short -p no:cacheprovider --continue-on-collection-errors "
            + " ".join(shlex.quote(path) for path in paths)
        )
        probe_agent = agent.model_copy(
            update={
                "lint_command": None,
                "test_commands": agent.test_commands.model_copy(
                    update={"unit": command, "contract": None}
                ),
            }
        )
        self._report("proactive_sandbox", phase=phase, tests=len(paths))
        result = self.runner.run_validation(
            sandbox_cfg=sandbox, agent_cfg=probe_agent, commit_sha=commit_sha, patches=tests
        )
        if result.failed_stage == "setup":
            return ProbeRun(setup_failed=True, output=_tail(result))
        output = "\n".join(e.stdout + "\n" + e.stderr for e in result.executions)
        return ProbeRun(outcomes=parse_outcomes(output, paths), output=output)

    def probe(
        self,
        candidates: list[EdgeTestCandidate],
        agent: AgentScopeConfig,
        sandbox: SandboxConfig,
        base_sha: str,
        head_sha: str,
        added_files: set[str],
    ) -> ProbeResult:
        result = ProbeResult(tried=len(candidates))
        usable: dict[str, EdgeTestCandidate] = {}
        for index, candidate in enumerate(candidates, start=1):
            # Teste sem asserção passa com qualquer código: não prova nada.
            if has_assertion(candidate.test_code):
                usable[probe_path(agent, index)] = candidate
            else:
                result.discarded += 1
        if not usable:
            return result

        head_tests = {p: c.test_code for p, c in usable.items()}
        head = self.run(agent, sandbox, head_sha, head_tests, "head")
        if head.setup_failed:
            raise RuntimeError(f"o setup da sandbox falhou na versão do PR:\n{head.output}")
        failing = {p: c for p, c in usable.items() if head.outcomes.get(p) == "failed"}
        result.discarded += sum(1 for p in usable if head.outcomes.get(p) in ("broken", "missing"))
        if not failing:
            return result

        base_tests = {p: c.test_code for p, c in failing.items()}
        base = self.run(agent, sandbox, base_sha, base_tests, "base")
        for path, candidate in failing.items():
            before = None if base.setup_failed else base.outcomes.get(path)
            new_code = candidate.file in added_files
            if before == "passed" or (new_code and before in ("broken", "missing", None)):
                result.findings.append(
                    ProactiveFinding(
                        kind=candidate.kind,
                        title=candidate.title,
                        file=candidate.file,
                        function=candidate.function,
                        test_path=path,
                        test_code=candidate.test_code,
                        evidence=_failure_block(head.output, path),
                        invariant=candidate.invariant,
                    )
                )
            elif before == "failed":
                result.pre_existing += 1
            else:
                result.discarded += 1
        return result


def _tail(result: Any) -> str:
    if not result.executions:
        return ""
    last = result.executions[-1]
    return (last.stdout + "\n" + last.stderr)[-EVIDENCE_CHARS:]
