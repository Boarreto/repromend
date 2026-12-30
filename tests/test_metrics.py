# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

from pathlib import Path
from typing import Literal

import pytest
from fastapi.testclient import TestClient

from repromend.daemon import api
from repromend.daemon.metrics import PROMETHEUS_CONTENT_TYPE, render_prometheus_metrics
from repromend.daemon.orchestrator.loop import HealingOutcome
from repromend.daemon.storage import EventStore
from repromend.daemon.token_usage import TokenUsageStore
from repromend.schemas.events import ErrorEvent

TOKEN = "metrics-secret-token-0123456789"


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    monkeypatch.setattr(api, "STATE_DIR", state)
    monkeypatch.setattr(api, "event_store", EventStore(state))
    monkeypatch.setitem(api._jobs, "running", 0)
    monkeypatch.setitem(api._jobs, "waiting", 0)
    monkeypatch.delenv("REPROMEND_TOKEN", raising=False)


def _client(host: str = "127.0.0.1") -> TestClient:
    return TestClient(api.app, base_url="http://127.0.0.1:8787", client=(host, 50000))


def _save_incident(
    event_id: str,
    *,
    status: Literal[
        "fixed", "repro_failed", "max_iterations_exceeded", "guardrail_blocked", "external"
    ]
    | None = None,
    progress_step: str | None = None,
    culprit_file: str = "app/secret/payments.py",
    message: str = "sensitive error detail",
    fingerprint: str = "fp-private-hash-999",
) -> None:
    api.event_store.save_event(
        ErrorEvent(
            event_id=event_id,
            fingerprint=fingerprint,
            environment="production",
            commit_sha="HEAD",
            exception_type="RuntimeError",
            exception_message=message,
            culprit_file=culprit_file,
            culprit_function="charge",
            frames=[],
        )
    )
    if progress_step is not None:
        api.event_store.append_progress(event_id, progress_step, {})
    if status is not None:
        api.event_store.save_outcome(
            event_id, "billing-agent", HealingOutcome(status=status, iterations_used=1)
        )


def test_metrics_format_counts_and_privacy(monkeypatch: pytest.MonkeyPatch) -> None:
    _save_incident("evt-fixed-1", status="fixed")
    _save_incident("evt-fixed-2", status="fixed")
    _save_incident("evt-failed-1", status="repro_failed")
    _save_incident("evt-running-1", progress_step="sandbox")
    monkeypatch.setitem(api._jobs, "running", 2)
    monkeypatch.setitem(api._jobs, "waiting", 3)
    TokenUsageStore(api.STATE_DIR).record(1200, 350)

    resp = _client().get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == PROMETHEUS_CONTENT_TYPE
    assert resp.headers["cache-control"] == "no-store"

    text = resp.text
    assert "# TYPE repromend_incidents gauge" in text
    assert 'repromend_incidents{result="fixed"} 2' in text
    assert 'repromend_incidents{result="repro_failed"} 1' in text
    assert 'repromend_incidents{result="running"} 1' in text
    assert "repromend_cycles_running 2" in text
    assert "repromend_cycles_waiting 3" in text
    assert "repromend_tokens_used_month 1550" in text
    assert 'repromend_tokens_used_month_by_kind{kind="prompt"} 1200' in text
    assert 'repromend_tokens_used_month_by_kind{kind="completion"} 350' in text

    # Private incident fields must never leak into metric labels or output.
    for forbidden in (
        "app/secret/payments.py",
        "sensitive error detail",
        "fp-private-hash-999",
        "evt-fixed-1",
    ):
        assert forbidden not in text


def test_metrics_requires_token_and_blocks_remote_without_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _client("192.168.0.20").get("/metrics").status_code == 403
    assert _client("127.0.0.1").get("/metrics").status_code == 200

    monkeypatch.setenv("REPROMEND_TOKEN", TOKEN)
    for host in ("127.0.0.1", "10.0.0.5"):
        client = _client(host)
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
        ok = client.get("/metrics", headers={"Authorization": f"Bearer {TOKEN}"})
        assert ok.status_code == 200
        assert "repromend_cycles_running 0" in ok.text


def test_render_metrics_sanitizes_unexpected_status_labels() -> None:
    body = render_prometheus_metrics(
        incidents_by_result={"fixed": 1, 'bad"\ninjected': 2},
        cycles_running=0,
        cycles_waiting=0,
        tokens_prompt_month=0,
        tokens_completion_month=0,
    )
    assert 'repromend_incidents{result="fixed"} 1' in body
    assert 'repromend_incidents{result="unknown"} 2' in body
    assert "injected" not in body
