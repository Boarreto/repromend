# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from repromend.daemon.orchestrator import loop
from repromend.daemon.orchestrator.loop import HealingOrchestrator, ReproTestProposal
from repromend.daemon.orchestrator.manual_llm import ManualLLMExchange, is_manual_model

VALID = {"test_filename": "test_repro.py", "test_code": "def test(): 1/0", "rationale": "x"}


def _answer_later(path: Path, content: str, delay: float = 0.2) -> threading.Thread:
    def write() -> None:
        deadline = time.monotonic() + 5
        while not path.parent.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(delay)
        path.write_text(content, encoding="utf-8")

    thread = threading.Thread(target=write)
    thread.start()
    return thread


def test_is_manual_model() -> None:
    assert is_manual_model("manual/piloto")
    assert not is_manual_model("anthropic/claude-sonnet-5-5")


def test_manual_exchange_writes_prompt_and_reads_response(tmp_path: Path) -> None:
    exchange = ManualLLMExchange(tmp_path / "e1", timeout_seconds=5, poll_seconds=0.05)
    response = tmp_path / "e1" / "01-ReproTestProposal.response.json"
    thread = _answer_later(response, json.dumps(VALID))

    result = exchange.ask("SISTEMA", "PEDIDO", ReproTestProposal)
    thread.join()

    assert result.test_filename == "test_repro.py"
    prompt = (tmp_path / "e1" / "01-ReproTestProposal.prompt.md").read_text(encoding="utf-8")
    assert "SISTEMA" in prompt and "PEDIDO" in prompt and '"test_code"' in prompt


def test_manual_exchange_rejects_invalid_and_keeps_waiting(tmp_path: Path) -> None:
    exchange = ManualLLMExchange(tmp_path, timeout_seconds=5, poll_seconds=0.05)
    response = tmp_path / "01-ReproTestProposal.response.json"
    first = _answer_later(response, '{"test_filename": "x.py"}')
    first.join()

    def fix_after_rejection() -> None:
        deadline = time.monotonic() + 5
        while not (tmp_path / "01-ReproTestProposal.error.txt").exists():
            if time.monotonic() > deadline:
                return
            time.sleep(0.02)
        response.write_text(json.dumps(VALID), encoding="utf-8")

    second = threading.Thread(target=fix_after_rejection)
    second.start()
    result = exchange.ask("S", "P", ReproTestProposal)
    second.join()

    assert result.rationale == "x"
    assert (tmp_path / "01-ReproTestProposal.response.rejected-1.json").exists()


def test_manual_exchange_times_out(tmp_path: Path) -> None:
    exchange = ManualLLMExchange(tmp_path, timeout_seconds=0.2, poll_seconds=0.05)
    with pytest.raises(TimeoutError):
        exchange.ask("S", "P", ReproTestProposal)


def test_api_base_is_passed_to_litellm(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _Message:
        content = json.dumps(VALID)

    class _Choice:
        message = _Message()

    class _Response:
        choices = [_Choice()]

    def fake_completion(**kwargs: Any) -> _Response:
        captured.update(kwargs)
        return _Response()

    monkeypatch.setattr(loop.litellm, "completion", fake_completion)
    orchestrator = HealingOrchestrator(
        model="ollama_chat/qwen",
        runner=None,  # type: ignore[arg-type]
        state_dir=Path("."),
        api_base="http://10.0.0.5:11434",
    )

    orchestrator._call_structured_llm("P", ReproTestProposal)

    assert captured["api_base"] == "http://10.0.0.5:11434"
    assert captured["model"] == "ollama_chat/qwen"
    # Modelos que não aceitam temperature (ex.: gemini-3.8-flash) não podem derrubar o ciclo.
    assert captured["drop_params"] is True


def _retry_orchestrator(monkeypatch: pytest.MonkeyPatch, failures: list[Exception]):
    """Orquestrador cujo modelo falha com `failures` antes de responder.

    Devolve o orquestrador, as chamadas, as esperas e os passos reportados.
    """

    class _Message:
        content = json.dumps(VALID)

    class _Choice:
        message = _Message()

    class _Response:
        choices = [_Choice()]

    calls: list[int] = []

    def fake_completion(**kwargs: Any) -> _Response:
        calls.append(1)
        if failures:
            raise failures.pop(0)
        return _Response()

    monkeypatch.setattr(loop.litellm, "completion", fake_completion)
    steps: list[tuple[str, dict[str, Any]]] = []
    orchestrator = HealingOrchestrator(
        model="gemini/gemini-3.8-flash",
        runner=None,  # type: ignore[arg-type]
        state_dir=Path("."),
        progress=lambda step, data: steps.append((step, data)),
        llm_retries=3,
        llm_retry_wait_seconds=10,
    )
    waits: list[float] = []
    orchestrator._sleep = waits.append
    return orchestrator, calls, waits, steps


def _busy() -> Exception:
    return loop.litellm.ServiceUnavailableError("high demand", "gemini", "gemini-3.8-flash")


def test_busy_model_is_retried_with_growing_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    orchestrator, calls, waits, steps = _retry_orchestrator(monkeypatch, [_busy(), _busy()])

    orchestrator._call_structured_llm("P", ReproTestProposal)

    assert len(calls) == 3
    assert waits == [10, 30]
    retries = [data for step, data in steps if step == "llm_retry"]
    assert [r["attempt"] for r in retries] == [1, 2]
    assert retries[0]["reason"] == "ServiceUnavailableError"


def test_gives_up_after_the_last_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    orchestrator, calls, waits, _ = _retry_orchestrator(monkeypatch, [_busy() for _ in range(5)])

    with pytest.raises(loop.litellm.ServiceUnavailableError):
        orchestrator._call_structured_llm("P", ReproTestProposal)

    assert len(calls) == 4
    assert waits == [10, 30, 90]


def test_other_errors_are_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    bad_key = loop.litellm.AuthenticationError("invalid key", "gemini", "gemini-3.8-flash")
    orchestrator, calls, waits, _ = _retry_orchestrator(monkeypatch, [bad_key])

    with pytest.raises(loop.litellm.AuthenticationError):
        orchestrator._call_structured_llm("P", ReproTestProposal)

    assert len(calls) == 1
    assert waits == []
