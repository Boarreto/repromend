# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""Regressões dos padrões de bug conhecidos (docs/LICOES.md).

Cada teste falhava antes da correção.
"""

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import litellm
import pytest
from fastapi import HTTPException

from repromend.daemon import api
from repromend.daemon.orchestrator import loop
from repromend.daemon.orchestrator.loop import (
    HealingOrchestrator,
    HealingOutcome,
    ReproTestProposal,
)
from repromend.daemon.scope.ast_mapper import (
    build_scope_context,
    is_safe_repo_path,
    match_agent_for_file,
)
from repromend.daemon.storage import EventStore
from repromend.daemon.vcs.github_pr import PRResult
from repromend.schemas.config import (
    AgentScopeConfig,
    SandboxConfig,
    ScopeFileConfig,
    TestCommandsConfig,
)
from repromend.schemas.events import ErrorEvent


def _event(**overrides: Any) -> ErrorEvent:
    data: dict[str, Any] = {
        "event_id": "evt1",
        "fingerprint": "fp",
        "exception_type": "ZeroDivisionError",
        "exception_message": "division by zero",
        "culprit_file": "app/modules/estoque/service.py",
        "culprit_function": "cobertura",
        "frames": [],
    }
    data.update(overrides)
    return ErrorEvent.model_validate(data)


def _agent() -> AgentScopeConfig:
    return AgentScopeConfig(
        name="estoque-guardian",
        owner_paths=["app/modules/estoque/**"],
        test_commands=TestCommandsConfig(unit="pytest"),
    )


# --- Caminho do evento saindo do repositório (guarda que não cobre tudo) ---


@pytest.mark.parametrize(
    "path",
    [
        "app/modules/estoque/../../../../segredo.txt",
        "app/modules/estoque/..\\..\\..\\segredo.txt",
        "/etc/passwd",
        "C:/Windows/win.ini",
        "",
    ],
)
def test_culprit_outside_the_repo_has_no_agent(path: str) -> None:
    assert not is_safe_repo_path(path)
    assert match_agent_for_file(path, ScopeFileConfig(agents=[_agent()])) is None


def test_safe_paths_still_match() -> None:
    config = ScopeFileConfig(agents=[_agent()])
    assert is_safe_repo_path("./app/modules/estoque/service.py")
    assert match_agent_for_file("app/modules/estoque/service.py", config) is not None


def test_scope_context_never_reads_outside_the_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "app/modules/estoque").mkdir(parents=True)
    (repo / "app/modules/estoque/service.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "segredo.txt").write_text("SEGREDO_DO_HOST", encoding="utf-8")

    context = build_scope_context(
        repo, _agent(), "app/modules/estoque/../../../segredo.txt", tmp_path / "state"
    )

    assert "SEGREDO" not in context.culprit_code
    assert all("SEGREDO" not in code for code in context.scope_files.values())
    assert list(context.scope_files) == ["app/modules/estoque/service.py"]


# --- Mesmo event_id ao mesmo tempo (ler antes de travar) ---


def test_second_save_of_the_same_event_fails(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    store.save_event(_event())
    with pytest.raises(FileExistsError):
        store.save_event(_event(exception_message="outro"))
    assert store.load_event("evt1").exception_message == "division by zero"


def test_concurrent_saves_keep_exactly_one(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    start = threading.Barrier(8)
    won: list[int] = []

    def save(n: int) -> None:
        start.wait()
        try:
            store.save_event(_event(exception_message=f"m{n}"))
            won.append(n)
        except FileExistsError:
            pass

    threads = [threading.Thread(target=save, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(won) == 1
    assert store.load_event("evt1").exception_message == f"m{won[0]}"


def test_api_answers_409_when_the_save_loses_the_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = EventStore(tmp_path)
    store.save_event(_event())
    monkeypatch.setattr(api, "event_store", store)
    with pytest.raises(HTTPException) as caught:
        api._save_new_event(_event())
    assert caught.value.status_code == 409


# --- Falha do GitHub depois da correção validada (um try para duas coisas) ---


def test_pr_failure_keeps_the_fix_as_a_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[bool] = []

    class _Creator:
        def __init__(self, dry_run: bool | None = None, **kwargs: Any) -> None:
            self.dry_run = bool(dry_run)

        def create_fix_pr(self, *args: Any, **kwargs: Any) -> PRResult:
            calls.append(self.dry_run)
            if not self.dry_run:
                raise RuntimeError("GitHub fora do ar")
            return PRResult(
                created=False,
                dry_run=True,
                branch_name="repromend/fix-evt1",
                draft_path=str(tmp_path / "draft.md"),
                message="rascunho",
            )

    monkeypatch.setattr(api, "GitHubPRCreator", _Creator)
    monkeypatch.setattr(api, "STATE_DIR", tmp_path)
    outcome = HealingOutcome(status="fixed", iterations_used=1, patches={"a.py": "x = 1\n"})

    result = api._open_pr(_agent(), _event(), outcome, SandboxConfig())

    assert calls == [False, True]
    assert result.dry_run and result.draft_path
    assert "RuntimeError" in result.message


# --- Chamada ao modelo sem limite de tempo (espera sem limite) ---


def test_llm_call_has_a_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_completion(**kwargs: Any) -> Any:
        seen.update(kwargs)
        content = ReproTestProposal(
            test_filename="test_repro.py",
            test_code="def test_x():\n    assert True\n",
            rationale="r",
        ).model_dump_json()
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    monkeypatch.setattr(litellm, "completion", fake_completion)
    orchestrator = HealingOrchestrator(
        model="anthropic/x",
        runner=None,
        state_dir=tmp_path,
        llm_timeout_seconds=42,  # type: ignore[arg-type]
    )
    orchestrator._ask_llm("prompt", ReproTestProposal)
    assert seen["timeout"] == 42


# --- Regras do projeto e checklist no prompt (regra escrita não basta) ---


def _context(agent: AgentScopeConfig) -> Any:
    from repromend.daemon.scope.ast_mapper import ScopeContextBundle

    return ScopeContextBundle(
        agent=agent, culprit_code="", scope_files={}, read_only_signatures={}, module_memory=""
    )


def test_guidance_and_checklists_reach_both_prompts(tmp_path: Path) -> None:
    agent = _agent().model_copy(update={"guidance": ["Trave a caixa antes de ler os eventos."]})
    orchestrator = HealingOrchestrator(model="anthropic/x", runner=None, state_dir=tmp_path)  # type: ignore[arg-type]
    prompts: list[str] = []
    orchestrator._call_structured_llm = lambda prompt, schema: prompts.append(prompt)  # type: ignore[method-assign,assignment,return-value]

    orchestrator._generate_repro_test(_event(), _context(agent))
    orchestrator._generate_patch(_event(), _context(agent), "def test_x(): ...", "saída")

    repro_prompt, patch_prompt = prompts
    for prompt in prompts:
        assert "REGRAS DO PROJETO" in prompt
        assert "- Trave a caixa antes de ler os eventos." in prompt
    assert "DETERMINÍSTICO" in repro_prompt
    assert "a trava (lock, FOR UPDATE, transação) vem antes da primeira leitura" in patch_prompt


def test_no_guidance_adds_no_section(tmp_path: Path) -> None:
    assert loop.project_rules(_agent()) == ""


def test_guidance_is_bounded() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        _agent().model_validate({**_agent().model_dump(), "guidance": ["x" * 401]})
    with pytest.raises(ValidationError):
        _agent().model_validate({**_agent().model_dump(), "guidance": ["x"] * 31})


# --- Teste de reprodução sem asserção aceitava qualquer conserto (até o que esconde o erro) ---


def test_has_assertion_accepts_assert_and_raises() -> None:
    assert loop.has_assertion("def test_a():\n    assert f() == 1\n")
    assert loop.has_assertion(
        "import pytest\n\ndef test_a():\n    with pytest.raises(KeyError):\n        f()\n"
    )
    assert loop.has_assertion(
        "from pytest import raises\n\ndef test_a():\n    with raises(E):\n        f()\n"
    )


def test_has_assertion_rejects_tests_that_only_call() -> None:
    assert not loop.has_assertion("def test_a():\n    f()\n")
    assert not loop.has_assertion("def test_a():\n    assert f()\n\ndef test_b():\n    g()\n")
    assert not loop.has_assertion("x = 1\n")


def test_weak_repro_test_is_asked_again(tmp_path: Path) -> None:
    orchestrator = HealingOrchestrator(model="anthropic/x", runner=None, state_dir=tmp_path)  # type: ignore[arg-type]
    weak = ReproTestProposal(
        test_filename="test_x.py", test_code="def test_x():\n    f()\n", rationale=""
    )
    good = ReproTestProposal(
        test_filename="test_x.py", test_code="def test_x():\n    assert f() == 1\n", rationale=""
    )
    answers = [weak, good]
    prompts: list[str] = []

    def fake(prompt: str, schema: Any) -> ReproTestProposal:
        prompts.append(prompt)
        return answers.pop(0)

    orchestrator._call_structured_llm = fake  # type: ignore[method-assign,assignment]
    steps: list[str] = []
    orchestrator._progress = lambda step, data: steps.append(step)

    repro = orchestrator._propose_repro_test(_event(), _context(_agent()))

    assert repro is good
    assert steps == ["repro_weak"]
    assert "SEU TESTE ANTERIOR FOI RECUSADO" in prompts[1]
    assert "SEU TESTE ANTERIOR FOI RECUSADO" not in prompts[0]


def test_invalid_python_in_the_repro_test_is_asked_again(tmp_path: Path) -> None:
    orchestrator = HealingOrchestrator(model="anthropic/x", runner=None, state_dir=tmp_path)  # type: ignore[arg-type]
    broken = ReproTestProposal(
        test_filename="test_x.py", test_code="from app import f\n\ndef:\n", rationale=""
    )
    good = ReproTestProposal(
        test_filename="test_x.py", test_code="def test_x():\n    assert f() == 1\n", rationale=""
    )
    answers = [broken, good]
    prompts: list[str] = []

    def fake(prompt: str, schema: Any) -> ReproTestProposal:
        prompts.append(prompt)
        return answers.pop(0)

    orchestrator._call_structured_llm = fake  # type: ignore[method-assign,assignment]
    steps: list[str] = []
    orchestrator._progress = lambda step, data: steps.append(step)

    assert orchestrator._propose_repro_test(_event(), _context(_agent())) is good
    assert steps == ["repro_invalid"]
    assert "não é Python válido" in prompts[1] and "linha 3" in prompts[1]


def test_prompts_ask_for_the_right_behavior(tmp_path: Path) -> None:
    orchestrator = HealingOrchestrator(model="anthropic/x", runner=None, state_dir=tmp_path)  # type: ignore[arg-type]
    prompts: list[str] = []
    orchestrator._call_structured_llm = lambda prompt, schema: prompts.append(prompt)  # type: ignore[method-assign,assignment,return-value]

    orchestrator._generate_repro_test(_event(), _context(_agent()))
    orchestrator._generate_patch(_event(), _context(_agent()), "def test_x(): ...", "saída")

    repro_prompt, patch_prompt = prompts
    assert "pytest.raises" in repro_prompt
    assert "só chama a função" in repro_prompt
    assert "lance essa exceção" in patch_prompt
