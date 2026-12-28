# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Testes de filtros de data/busca em incidentes e das rotas /api/agents e /api/proactive."""

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from repromend.daemon import api, cli
from repromend.daemon.orchestrator.loop import HealingOutcome
from repromend.daemon.storage import EventStore, parse_date_bound
from repromend.schemas.events import ErrorEvent


def _event(
    event_id: str,
    *,
    timestamp: datetime,
    exception_type: str = "ValueError",
    exception_message: str = "falha de teste",
    culprit_file: str = "app/modules/estoque/service.py",
    culprit_function: str = "baixar_saldo",
) -> ErrorEvent:
    return ErrorEvent(
        event_id=event_id,
        fingerprint=f"fp-{event_id}",
        timestamp=timestamp,
        exception_type=exception_type,
        exception_message=exception_message,
        culprit_file=culprit_file,
        culprit_function=culprit_function,
        frames=[],
    )


def _seed(store: EventStore) -> None:
    base = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    specs = [
        ("evt-old", base - timedelta(days=10), "KeyError", "sku ausente", "pedidos", "fixed"),
        ("evt-mid", base, "ValueError", "saldo negativo", "estoque", "error"),
        (
            "evt-new",
            base + timedelta(days=5),
            "ZeroDivisionError",
            "media zero",
            "estoque",
            "fixed",
        ),
    ]
    for idx, (eid, ts, exc, msg, agent, status) in enumerate(specs):
        path = store.save_event(
            _event(eid, timestamp=ts, exception_type=exc, exception_message=msg)
        )
        mtime = (base + timedelta(minutes=idx)).timestamp()
        os.utime(path, (mtime, mtime))
        store.append_progress(eid, "received", {"agent": agent})
        if status == "fixed":
            store.save_outcome(eid, agent, HealingOutcome(status="fixed", iterations_used=1))
        else:
            store.append_progress(eid, "error", {"message": "erro"})


def test_cli_incidents_filters_before_limit(tmp_path: Path) -> None:
    _seed(EventStore(tmp_path))
    runner = CliRunner()
    args = ["incidents", "--state-dir", str(tmp_path), "--limit", "1"]

    newest = runner.invoke(cli.app, args)
    assert newest.exit_code == 0, newest.output
    assert len(newest.output.splitlines()) == 2
    assert "2026-12-15" in newest.output
    assert "fixed" in newest.output

    filtered = runner.invoke(cli.app, [*args, "--status", "error"])
    assert filtered.exit_code == 0, filtered.output
    assert len(filtered.output.splitlines()) == 2
    assert "2026-12-10" in filtered.output
    assert "error" in filtered.output
    assert "estoque" in filtered.output
    assert "app/modules/estoque/service.py" in filtered.output
    assert "saldo negativo" not in filtered.output


@pytest.mark.parametrize("invalid", ["erro", "unknown", ""])
def test_cli_incidents_rejects_unknown_status(tmp_path: Path, invalid: str) -> None:
    state = tmp_path / "missing"
    args = ["incidents", "--state-dir", str(state)]
    runner = CliRunner()
    result = runner.invoke(cli.app, [*args, "--status", invalid])
    assert result.exit_code == 2, result.output
    assert "Nenhum incidente" not in result.output
    assert not state.exists()
    help_text = runner.invoke(cli.app, [*args, "--help"]).output
    for valid in (
        "received",
        "queued",
        "running",
        "waiting_llm",
        "error",
        "done",
        "fixed",
        "repro_failed",
        "max_iterations_exceeded",
        "guardrail_blocked",
        "external",
    ):
        assert valid in result.output
        assert valid in help_text
        accepted = runner.invoke(cli.app, [*args, "--status", valid])
        assert accepted.exit_code == 0, accepted.output


def test_cli_incidents_only_prints_safe_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REPROMEND_STATE_DIR", str(tmp_path))
    store = EventStore(tmp_path)
    secret = "sk-ant-" + "x" * 24
    store.save_event(
        _event(
            "evt",
            timestamp=datetime(2026, 12, 1, tzinfo=UTC),
            exception_message="private payload",
            culprit_file=f"app/{secret}/file.py",
        )
    )
    store.append_progress("evt", "received", {"agent": "worker\nextra", "body": "private data"})

    result = CliRunner().invoke(cli.app, ["incidents"])
    assert result.exit_code == 0, result.output
    assert "file.py" in result.output
    assert "worker" in result.output
    assert len(result.output.splitlines()) == 2
    assert secret not in result.output
    assert "private" not in result.output


@pytest.mark.parametrize(
    ("charset", "expected"),
    [
        ("ascii", "app/caf?/??/a.py"),
        ("cp1252", "app/café/??/a.py"),
        ("utf-8", "app/café/日本/a.py"),
    ],
)
def test_cli_incidents_respects_output_encoding(
    tmp_path: Path, charset: str, expected: str
) -> None:
    store = EventStore(tmp_path)
    store.save_event(
        _event(
            "evt", timestamp=datetime(2026, 12, 1, tzinfo=UTC), culprit_file="app/café/日本/a.py"
        )
    )

    result = CliRunner(charset=charset).invoke(cli.app, ["incidents", "--state-dir", str(tmp_path)])
    assert result.exit_code == 0, result.exception
    header, row = result.stdout.splitlines()
    assert header == "Data\tStatus\tAgente\tArquivo"
    assert row.split("\t")[-1] == expected


def test_cli_incidents_empty_state_is_read_only(tmp_path: Path) -> None:
    state = tmp_path / "missing"
    args = ["incidents", "--state-dir", str(state)]
    runner = CliRunner()
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert "Nenhum incidente" in result.output
    assert not state.exists()
    assert runner.invoke(cli.app, [*args, "--limit", "0"]).exit_code == 2


def test_parse_date_bound_handles_date_and_iso() -> None:
    start = parse_date_bound("2026-12-10", end_of_day=False)
    end = parse_date_bound("2026-12-10", end_of_day=True)
    assert start == datetime(2026, 12, 10, 0, 0, 0, tzinfo=UTC)
    assert end == datetime(2026, 12, 10, 23, 59, 59, 999999, tzinfo=UTC)
    assert parse_date_bound("2026-12-10T15:30:00Z") == datetime(2026, 12, 10, 15, 30, tzinfo=UTC)
    with pytest.raises(ValueError):
        parse_date_bound("data-invalida")


def test_list_incidents_filters_before_limit(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "state")
    _seed(store)

    # Mesmo com limit=1, o filtro de data encontra o incidente antigo sem ser cortado antes.
    old_only = store.list_incidents(
        limit=1,
        since=parse_date_bound("2026-11-29", end_of_day=False),
        until=parse_date_bound("2026-12-01", end_of_day=True),
    )
    assert [inc["event_id"] for inc in old_only] == ["evt-old"]

    by_query = store.list_incidents(limit=10, query="media zero")
    assert [inc["event_id"] for inc in by_query] == ["evt-new"]

    by_agent_status = store.list_incidents(limit=10, agent="estoque", status="error")
    assert [inc["event_id"] for inc in by_agent_status] == ["evt-mid"]


def test_read_agent_memory_and_list_proactive_reports(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "state")
    store.memory_dir.mkdir(parents=True)
    (store.memory_dir / "estoque.md").write_text(
        "\n- Nunca permitir saldo negativo.\n- Tratar lote=None.\n", encoding="utf-8"
    )
    assert store.read_agent_memory("estoque") == [
        "Nunca permitir saldo negativo.",
        "Tratar lote=None.",
    ]
    assert store.read_agent_memory("../fora") == []
    assert store.read_agent_memory("inexistente") == []

    store.proactive_dir.mkdir(parents=True)
    (store.proactive_dir / "12-abcdef-estoque.json").write_text(
        json.dumps(
            {"agent_name": "estoque", "pr_number": 12, "status": "findings", "findings": []}
        ),
        encoding="utf-8",
    )
    (store.proactive_dir / "quebrado.json").write_text("{", encoding="utf-8")
    reports = store.list_proactive_reports()
    assert len(reports) == 1
    assert reports[0]["id"] == "12-abcdef-estoque"
    assert reports[0]["pr_number"] == 12


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    scope = tmp_path / "agent-scope.yaml"
    scope.write_text(
        "version: 1\n"
        "agents:\n"
        "  - name: estoque\n"
        "    owner_paths: ['app/modules/estoque/**']\n"
        "    read_only_context: ['app/money.py']\n"
        "    test_commands: {unit: 'pytest'}\n"
        "    guidance: ['Travar produto antes de ler saldo.']\n"
        "    proactive: {enabled: true}\n",
        encoding="utf-8",
    )
    store = EventStore(tmp_path / "state")
    _seed(store)
    store.memory_dir.mkdir(parents=True, exist_ok=True)
    (store.memory_dir / "estoque.md").write_text("- Saldo >= 0 sempre.\n", encoding="utf-8")
    store.proactive_dir.mkdir(parents=True, exist_ok=True)
    (store.proactive_dir / "42-123456-estoque.json").write_text(
        json.dumps({"agent_name": "estoque", "pr_number": 42, "status": "clean", "findings": []}),
        encoding="utf-8",
    )
    monkeypatch.setattr(api, "SCOPE_FILE", scope)
    monkeypatch.setattr(api, "event_store", store)
    monkeypatch.delenv("REPROMEND_TOKEN", raising=False)
    return TestClient(api.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 50000))


def test_api_incidents_filters_and_validation(client: TestClient) -> None:
    res = client.get("/api/incidents?since=2026-12-10&until=2026-12-10")
    assert res.status_code == 200
    assert [i["event_id"] for i in res.json()["incidents"]] == ["evt-mid"]

    res_q = client.get("/api/incidents?q=KeyError")
    assert res_q.status_code == 200
    assert [i["event_id"] for i in res_q.json()["incidents"]] == ["evt-old"]

    bad_date = client.get("/api/incidents?since=nao-e-data")
    assert bad_date.status_code == 422

    inverted = client.get("/api/incidents?since=2026-12-15&until=2026-12-10")
    assert inverted.status_code == 422


def test_api_agents_and_proactive_endpoints(client: TestClient) -> None:
    agents = client.get("/api/agents").json()["agents"]
    assert len(agents) == 1
    assert agents[0]["name"] == "estoque"
    assert agents[0]["owner_paths"] == ["app/modules/estoque/**"]
    assert agents[0]["read_only_context"] == ["app/money.py"]
    assert agents[0]["proactive"]["enabled"] is True
    assert agents[0]["memory"] == ["Saldo >= 0 sempre."]

    reports = client.get("/api/proactive").json()["reports"]
    assert len(reports) == 1
    assert reports[0]["pr_number"] == 42
    assert reports[0]["status"] == "clean"
