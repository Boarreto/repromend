# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Consumo de tokens do mês: contagem, limite, virada de mês e registro no ciclo."""

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import litellm
import pytest
from pydantic import BaseModel

from repromend.daemon import token_usage
from repromend.daemon.orchestrator.loop import HealingOrchestrator
from repromend.daemon.token_usage import BUDGET_ENV, TokenUsageStore


class _Answer(BaseModel):
    value: str


def _response(content: str, prompt: int, completion: int) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion),
    )


def _orchestrator(tmp_path: Path) -> HealingOrchestrator:
    return HealingOrchestrator(model="test/model", runner=None, state_dir=tmp_path, llm_retries=0)


def test_counts_accumulate_across_instances(tmp_path: Path) -> None:
    TokenUsageStore(tmp_path).record(100, 20)
    TokenUsageStore(tmp_path).record(5, 5)

    summary = TokenUsageStore(tmp_path).summary()
    assert summary["total_tokens"] == 130
    assert summary["calls"] == 2
    assert summary["budget"] is None and summary["percent"] is None
    assert summary["level"] == "ok"


@pytest.mark.parametrize(("used", "level"), [(79, "ok"), (80, "warn"), (100, "over")])
def test_level_follows_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, used: int, level: str
) -> None:
    monkeypatch.setenv(BUDGET_ENV, "100")
    TokenUsageStore(tmp_path).record(used, 0)

    summary = TokenUsageStore(tmp_path).summary()
    assert (summary["percent"], summary["level"]) == (used, level)


@pytest.mark.parametrize("raw", ["", "abc", "0", "-5", "1.5", "\u00b2"])
def test_invalid_budget_means_no_limit(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv(BUDGET_ENV, raw)
    assert token_usage.monthly_budget() is None


def test_warns_once_per_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(BUDGET_ENV, "1_000")
    store = TokenUsageStore(tmp_path)
    with caplog.at_level(logging.WARNING, logger="repromend.tokens"):
        for _ in range(4):
            store.record(300, 0)

    assert [r.getMessage().split(" em ")[1].split("%")[0] for r in caplog.records] == ["90", "120"]


def test_new_month_starts_from_zero(tmp_path: Path) -> None:
    (tmp_path / "token_usage.json").write_text(
        json.dumps({"month": "2000-01", "prompt_tokens": 999, "calls": 3}), encoding="utf-8"
    )
    assert TokenUsageStore(tmp_path).summary()["total_tokens"] == 0


def test_broken_file_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "token_usage.json").write_text("{quebrado", encoding="utf-8")
    store = TokenUsageStore(tmp_path)
    store.record(1, 1)
    assert store.summary()["total_tokens"] == 2


def test_unwritable_state_does_not_raise(tmp_path: Path) -> None:
    blocker = tmp_path / "arquivo"
    blocker.write_text("x", encoding="utf-8")
    TokenUsageStore(blocker).record(1, 1)


def test_old_rate_limit_is_no_longer_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TokenUsageStore(tmp_path)
    store.record_rate_limit()
    recorded = store.summary()["rate_limited_at"]
    assert recorded is not None

    monkeypatch.setattr(token_usage.time, "time", lambda: recorded + 25 * 3600)
    assert store.summary()["rate_limited_at"] is None


def test_llm_call_records_usage_even_with_invalid_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter([_response('{"value": "ok"}', 40, 2), _response("não é json", 10, 1)])
    monkeypatch.setattr(litellm, "completion", lambda **_: next(answers))
    orchestrator = _orchestrator(tmp_path)

    assert orchestrator.ask("pergunta", _Answer).value == "ok"
    with pytest.raises(ValueError):
        orchestrator.ask("pergunta", _Answer)

    summary = TokenUsageStore(tmp_path).summary()
    assert (summary["total_tokens"], summary["calls"]) == (53, 2)


def test_llm_rate_limit_is_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(**_: object) -> None:
        raise litellm.RateLimitError("limite", llm_provider="test", model="test/model")

    monkeypatch.setattr(litellm, "completion", refuse)

    with pytest.raises(litellm.RateLimitError):
        _orchestrator(tmp_path).ask("pergunta", _Answer)

    assert TokenUsageStore(tmp_path).summary()["rate_limited_at"] is not None


def test_status_reports_the_month(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from repromend.daemon import api

    monkeypatch.setattr(api, "STATE_DIR", tmp_path)
    monkeypatch.setattr(api, "_docker_status", lambda: {"ok": False})
    monkeypatch.setenv(BUDGET_ENV, "100")
    TokenUsageStore(tmp_path).record(70, 15)

    usage = api.api_status()["token_usage"]
    assert (usage["total_tokens"], usage["percent"], usage["level"]) == (85, 85, "warn")
