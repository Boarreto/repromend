# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from repromend.daemon import api
from repromend.daemon.orchestrator.loop import (
    HealingOrchestrator,
    HealingOutcome,
    PatchProposal,
    ReproTestProposal,
)
from repromend.daemon.scope.ast_mapper import ScopeContextBundle
from repromend.daemon.storage import EventStore
from repromend.schemas.config import AgentScopeConfig, SandboxConfig, TestCommandsConfig
from repromend.schemas.events import CommandExecution, ErrorEvent, SandboxResult


def _event(event_id: str = "evt1") -> ErrorEvent:
    return ErrorEvent(
        event_id=event_id,
        fingerprint="fp",
        exception_type="ZeroDivisionError",
        exception_message="division by zero",
        culprit_file="app/modules/estoque/service.py",
        culprit_function="cobertura",
        frames=[],
    )


def test_status_follows_the_timeline(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    store.save_event(_event())
    assert store.list_incidents()[0]["status"] == "received"

    store.append_progress("evt1", "received", {"agent": "estoque-guardian"})
    store.append_progress("evt1", "llm_request", {"schema": "ReproTestProposal"})
    incident = store.list_incidents()[0]
    assert incident["status"] == "waiting_llm"
    assert incident["agent"] == "estoque-guardian"

    store.append_progress("evt1", "llm_response", {"schema": "ReproTestProposal"})
    assert store.list_incidents()[0]["status"] == "running"

    store.append_progress("evt1", "error", {"message": "boom"})
    assert store.list_incidents()[0]["status"] == "error"

    (tmp_path / "outcomes" / "evt1.json").write_text(
        json.dumps({"event_id": "evt1", "outcome": {"status": "fixed"}}), encoding="utf-8"
    )
    assert store.list_incidents()[0]["status"] == "fixed"


def test_detail_lists_llm_exchanges_and_draft(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    store.save_event(_event())
    exchange = tmp_path / "llm" / "evt1"
    exchange.mkdir(parents=True)
    (exchange / "01-ReproTestProposal.prompt.md").write_text("PEDIDO", encoding="utf-8")
    (exchange / "01-ReproTestProposal.response.json").write_text("{}", encoding="utf-8")
    (exchange / "02-PatchProposal.prompt.md").write_text("PEDIDO 2", encoding="utf-8")
    (tmp_path / "pr_drafts").mkdir()
    (tmp_path / "pr_drafts" / "pr_evt1.md").write_text("# PR", encoding="utf-8")

    detail = store.incident_detail("evt1")

    assert detail is not None
    assert [x["name"] for x in detail["llm"]] == ["01-ReproTestProposal", "02-PatchProposal"]
    assert detail["llm"][0]["response"] == "{}"
    assert detail["llm"][1]["response"] is None
    assert detail["pr_draft"] == "# PR"


@pytest.mark.parametrize("bad", ["../evt1", "a/b", "x" * 65, ""])
def test_unsafe_event_ids_never_touch_files(tmp_path: Path, bad: str) -> None:
    store = EventStore(tmp_path)
    assert store.incident_detail(bad) is None
    store.append_progress(bad, "received")
    assert list((tmp_path / "progress").iterdir()) == []
    with pytest.raises(ValueError):
        store.save_event(_event(bad))


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    scope = tmp_path / "agent-scope.yaml"
    scope.write_text(
        "version: 1\nagents:\n  - name: estoque-guardian\n"
        "    owner_paths: ['app/modules/estoque/**']\n"
        "    test_commands: {unit: 'pytest'}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(api, "SCOPE_FILE", scope)
    monkeypatch.setattr(api, "event_store", EventStore(tmp_path / "state"))
    monkeypatch.delenv("REPROMEND_TOKEN", raising=False)
    return TestClient(api.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 50000))


def test_ignored_scope_is_visible_without_starting_a_job(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(api, "_docker_status", lambda: {"ok": False})
    monkeypatch.setattr(api, "_run_healing_job", lambda *_: pytest.fail("unexpected repair"))
    monkeypatch.setattr(api, "_run_external_job", lambda *_: pytest.fail("unexpected triage"))
    assert client.get("/api/status").json()["ignored_scope"] == {"total": 0, "files": []}

    payload = _event().model_dump(mode="json")
    payload["culprit_file"] = "shared/alice@example.org/report.py\n\x1b[31m"
    payload["exception_type"] = "ValueError\r\nalice@example.org"
    for _ in range(2):
        response = client.post("/events", json=payload)
        assert response.status_code == 202
        assert response.json() == {"status": "ignored", "reason": "file_outside_any_agent_scope"}

    ignored = client.get("/api/status").json()["ignored_scope"]
    assert ignored["total"] == 2
    assert len(ignored["files"]) == 1
    filename = ignored["files"][0]
    assert "report.py" in filename
    warning = next(r.getMessage() for r in caplog.records if "owner_paths" in r.getMessage())
    assert filename in warning and "ValueError" in warning
    assert "alice@example.org" not in warning
    assert warning.isprintable()
    assert client.get("/api/incidents").json() == {"incidents": []}
    assert EventStore(api.event_store.state_dir).ignored_scope() == ignored


@pytest.mark.parametrize("failure_stage", ["write", "replace"])
def test_ignored_scope_responds_and_recovers_after_persistence_failure(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure_stage: str,
) -> None:
    monkeypatch.setattr(api, "_docker_status", lambda: {"ok": False})
    monkeypatch.setattr(api, "_run_healing_job", lambda *_: pytest.fail("unexpected repair"))
    monkeypatch.setattr(api, "_run_external_job", lambda *_: pytest.fail("unexpected triage"))
    state_dir = api.event_store.state_dir
    stored = state_dir / "ignored_scope.json"
    temporary = stored.with_suffix(".tmp")
    http_client = TestClient(
        api.app,
        base_url=str(client.base_url),
        client=("127.0.0.1", 50000),
        raise_server_exceptions=False,
    )

    def ignore(filename: str) -> None:
        payload = _event().model_dump(mode="json")
        payload["culprit_file"] = filename
        response = http_client.post("/events", json=payload)
        assert response.status_code == 202
        assert response.json() == {"status": "ignored", "reason": "file_outside_any_agent_scope"}

    ignore("shared/first.py")
    original = stored.read_bytes()
    with monkeypatch.context() as failing:
        if failure_stage == "write":
            temporary.mkdir()  # A directory at the temporary filename prevents writing it.
        else:
            replace = os.replace

            def locked_replace(src: Any, dst: Any) -> None:
                if Path(dst) == stored:
                    raise PermissionError("private-state-path@example.org")
                replace(src, dst)

            failing.setattr(os, "replace", locked_replace)
        try:
            ignore("shared/second.py")
            ignore("shared/second.py")
        finally:
            if failure_stage == "write":
                temporary.rmdir()

    assert stored.read_bytes() == original
    assert client.get("/api/status").json()["ignored_scope"] == {
        "total": 3,
        "files": ["shared/second.py", "shared/first.py"],
    }
    warnings = [record for record in caplog.records if record.name == "repromend.daemon.storage"]
    assert len(warnings) == 2
    assert all(
        record.levelname == "WARNING" and "ignored_scope" in record.message for record in warnings
    )
    assert "private-state-path@example.org" not in caplog.text
    assert client.get("/api/incidents").json() == {"incidents": []}

    ignore("shared/third.py")
    expected = {"total": 4, "files": ["shared/third.py", "shared/second.py", "shared/first.py"]}
    assert client.get("/api/status").json()["ignored_scope"] == expected
    assert EventStore(state_dir).ignored_scope() == expected


def test_clear_ignored_scope_requires_panel_and_survives_restart(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = api.event_store.state_dir
    api.event_store.record_ignored_scope("shared/report.py")
    monkeypatch.setattr(api, "event_store", EventStore(state_dir))

    assert client.delete("/api/ignored-scope").status_code == 403
    assert api.event_store.ignored_scope() == {"total": 1, "files": ["shared/report.py"]}
    assert client.delete("/api/ignored-scope", headers=PANEL).status_code == 200
    assert api.event_store.ignored_scope() == {"total": 0, "files": []}
    assert EventStore(state_dir).ignored_scope() == {"total": 0, "files": []}


def test_ignored_scope_bounds_recent_files(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api, "_docker_status", lambda: {"ok": False})
    for i in range(7):
        payload = _event().model_dump(mode="json")
        payload["culprit_file"] = f"shared/{i}.py"
        assert client.post("/events", json=payload).status_code == 202

    ignored = client.get("/api/status").json()["ignored_scope"]
    assert ignored == {"total": 7, "files": [f"shared/{i}.py" for i in range(6, 1, -1)]}


def test_ui_and_incident_endpoints(client: TestClient) -> None:
    page = client.get("/ui")
    assert page.status_code == 200 and "ReproMend" in page.text

    assert client.get("/api/incidents").json() == {"incidents": []}
    assert client.get("/api/incidents/nope").status_code == 404
    assert client.get("/api/info").json()["agents"] == ["estoque-guardian"]


def test_ui_page_loads_no_external_resources(client: TestClient) -> None:
    page = client.get("/ui")
    assert page.status_code == 200
    # O daemon roda em 127.0.0.1, muitas vezes sem internet: abrir o painel
    # não pode pedir nada fora (fontes incluídas). Link <a> que a pessoa
    # clica se quiser pode; recurso que o navegador carrega sozinho, não.
    external = re.findall(
        r'<(?:link|script|img|iframe)\b[^>]*\b(?:href|src)="(https?://[^"]+)"',
        page.text,
    )
    assert external == []
    assert "fonts.googleapis.com" not in page.text
    assert "fonts.gstatic.com" not in page.text


def test_ingest_rejects_unsafe_event_id(client: TestClient) -> None:
    payload = _event("../../x").model_dump(mode="json")
    assert client.post("/events", json=payload).status_code == 422


class _FakeRunner:
    def __init__(self) -> None:
        self.calls = 0

    def run_validation(self, **_: Any) -> SandboxResult:
        self.calls += 1
        if self.calls == 1:  # RED: o teste de reprodução falha com a exceção original
            run = CommandExecution(
                command="pytest repro",
                exit_code=1,
                stdout="E       ZeroDivisionError: division by zero",
                stderr="",
                duration_seconds=0.1,
            )
            return SandboxResult(run_id="r1", success=False, failed_stage="repro", executions=[run])
        run = CommandExecution(
            command="pytest", exit_code=0, stdout="ok", stderr="", duration_seconds=0.1
        )
        return SandboxResult(run_id="r2", success=True, executions=[run])


def test_orchestrator_reports_each_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steps: list[tuple[str, dict[str, Any]]] = []
    agent = AgentScopeConfig(
        name="estoque-guardian",
        owner_paths=["app/modules/estoque/**"],
        test_commands=TestCommandsConfig(unit="pytest"),
    )
    orchestrator = HealingOrchestrator(
        model="mock",
        runner=_FakeRunner(),  # type: ignore[arg-type]
        state_dir=tmp_path,
        progress=lambda step, data: steps.append((step, data)),
    )
    answers = iter(
        [
            ReproTestProposal(
                test_filename="test_r.py",
                test_code="def test_r():\n    assert False\n",
                rationale="r",
            ),
            PatchProposal(
                root_cause="sem guarda",
                files={"app/modules/estoque/service.py": "ok"},
                learned_invariant="venda zero",
            ),
        ]
    )
    monkeypatch.setattr(orchestrator, "_ask_llm", lambda prompt, schema: next(answers))
    context = ScopeContextBundle(agent, "", {}, {}, "")

    outcome = orchestrator.heal(_event(), SandboxConfig(), context)

    assert outcome.status == "fixed"
    assert [name for name, _ in steps] == [
        "llm_request",
        "llm_response",
        "repro_proposed",
        "sandbox_started",
        "sandbox_finished",
        "repro_confirmed",
        "llm_request",
        "llm_response",
        "patch_proposed",
        "sandbox_started",
        "sandbox_finished",
    ]
    red = steps[4][1]
    assert red["phase"] == "red" and red["failed_stage"] == "repro"
    assert red["executions"][0]["output_tail"] == "E       ZeroDivisionError: division by zero"


# --- Rodar de novo pelo painel ---

PANEL = {"X-ReproMend-Panel": "1"}


def _finished(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Incidente salvo com desfecho e com uma troca do modo manual; captura os ciclos."""
    store: EventStore = api.event_store
    store.save_event(_event())
    store.append_progress("evt1", "received", {"agent": "estoque-guardian"})
    store.save_outcome(
        "evt1",
        "estoque-guardian",
        HealingOutcome(status="max_iterations_exceeded", iterations_used=3),
    )
    (store.llm_dir / "evt1").mkdir(parents=True)
    (store.llm_dir / "evt1" / "01-ReproTestProposal.response.json").write_text("{}")
    started: list[str] = []
    monkeypatch.setattr(api, "_run_healing_job", lambda event: started.append(event.event_id))
    return started


def test_replay_runs_the_cycle_again(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    started = _finished(client, monkeypatch)

    response = client.post("/api/incidents/evt1/replay", headers=PANEL)

    assert response.status_code == 202, response.text
    assert started == ["evt1"]
    detail = client.get("/api/incidents/evt1").json()
    assert detail["status"] == "running"
    assert detail["outcome"] is None
    assert detail["llm"] == []  # o modo manual não reaproveita a resposta da rodada anterior
    assert [p["step"] for p in detail["progress"]][-2:] == ["replay", "received"]
    assert list((api.event_store.outcomes_dir / "replaced").glob("evt1-*.json"))


def test_replay_refuses_a_running_cycle(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = _finished(client, monkeypatch)
    assert client.post("/api/incidents/evt1/replay", headers=PANEL).status_code == 202

    assert client.post("/api/incidents/evt1/replay", headers=PANEL).status_code == 409
    assert started == ["evt1"]


def test_replay_needs_the_panel_header_and_a_known_incident(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = _finished(client, monkeypatch)

    assert client.post("/api/incidents/evt1/replay").status_code == 403
    assert client.post("/api/incidents/nope/replay", headers=PANEL).status_code == 404
    assert started == []


def test_activity_is_paginated_newest_first(client: TestClient) -> None:
    store: EventStore = api.event_store
    for i in range(3):
        store.save_event(_event(f"evt{i}"))
        for step in ("received", "context_built", "llm_request"):
            store.append_progress(f"evt{i}", step, {"agent": "estoque-guardian"})

    first = client.get("/api/activity?per_page=4").json()
    last = client.get("/api/activity?per_page=4&page=3").json()

    assert (first["total"], first["pages"], first["page"]) == (9, 3, 1)
    assert len(first["entries"]) == 4 and len(last["entries"]) == 1
    stamps = [e["at"] for e in first["entries"]]
    assert stamps == sorted(stamps, reverse=True)
    # Página além do fim cai na última; tamanho fora do limite é cortado.
    assert client.get("/api/activity?per_page=4&page=99").json()["page"] == 3
    assert client.get("/api/activity?per_page=5000").json()["per_page"] == 100
