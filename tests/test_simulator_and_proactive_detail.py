# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Testes do simulador de escopo/triagem (`POST /api/simulate`) e detalhe proativo."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from repromend.daemon import api
from repromend.daemon.simulator import simulate_incident
from repromend.daemon.storage import EventStore
from repromend.schemas.config import load_scope_config

PANEL = {"X-ReproMend-Panel": "1"}


@pytest.fixture
def sim_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Path, Path]:
    repo = tmp_path / "repo"
    (repo / "app/estoque").mkdir(parents=True)
    (repo / "app/estoque/service.py").write_text("def saldo():\n    return 1\n", encoding="utf-8")
    (repo / "app/money.py").write_text("def round_val(x: float) -> float:\n    return x\n")
    scope = repo / "agent-scope.yaml"
    scope.write_text(
        "version: 1\n"
        "agents:\n"
        "  - name: estoque\n"
        "    owner_paths: ['app/estoque/**']\n"
        "    read_only_context: ['app/money.py']\n"
        "    test_commands: {unit: 'pytest'}\n"
        "    guidance: ['Nunca permitir saldo negativo.']\n",
        encoding="utf-8",
    )
    state = tmp_path / "state"
    store = EventStore(state)
    store.memory_dir.mkdir(parents=True, exist_ok=True)
    (store.memory_dir / "estoque.md").write_text("- Divisor != 0\n", encoding="utf-8")
    store.proactive_dir.mkdir(parents=True, exist_ok=True)
    (store.proactive_dir / "99-abc123-estoque.json").write_text(
        json.dumps(
            {
                "agent_name": "estoque",
                "pr_number": 99,
                "status": "findings",
                "summary": "1 bug provado.",
                "findings": [
                    {
                        "kind": "edge_case",
                        "title": "Divisão por zero",
                        "file": "app/estoque/service.py",
                        "test_code": "def test_x(): assert True",
                        "evidence": "ZeroDivisionError",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(api, "REPO_PATH", repo)
    monkeypatch.setattr(api, "SCOPE_FILE", scope)
    monkeypatch.setattr(api, "STATE_DIR", state)
    monkeypatch.setattr(api, "event_store", store)
    monkeypatch.delenv("REPROMEND_TOKEN", raising=False)
    client = TestClient(api.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 50000))
    return client, repo, state


def test_simulate_routes_in_scope_external_ignored_and_blocks_traversal(
    sim_env: tuple[TestClient, Path, Path],
) -> None:
    _, repo, state = sim_env
    cfg = load_scope_config(repo / "agent-scope.yaml")

    in_scope = simulate_incident(
        repo_path=repo,
        state_dir=state,
        config=cfg,
        culprit_file="app/estoque/service.py",
        exception_type="ZeroDivisionError",
        exception_message="division by zero",
    )
    assert in_scope["decision"] == "queued"
    assert in_scope["agent"] == "estoque"
    assert "app/estoque/service.py" in in_scope["scope"]["matched_files"]
    assert in_scope["scope"]["read_only_files"] == ["app/money.py"]
    assert in_scope["scope"]["memory_notes"] == 1

    external = simulate_incident(
        repo_path=repo,
        state_dir=state,
        config=cfg,
        culprit_file="app/client.py",
        exception_type="ReadTimeout",
        exception_module="httpx",
        exception_message="timed out",
        exception_url="https://api.parceiro.example/v1?api_key=SEGREDO",
    )
    assert external["decision"] == "external"
    assert "SEGREDO" not in json.dumps(external)

    ignored = simulate_incident(
        repo_path=repo,
        state_dir=state,
        config=cfg,
        culprit_file="app/financeiro/fatura.py",
    )
    assert ignored["decision"] == "ignored"

    blocked = simulate_incident(
        repo_path=repo,
        state_dir=state,
        config=cfg,
        culprit_file="app/estoque/../../../etc/passwd",
    )
    assert blocked["decision"] == "blocked"
    assert blocked["safe_path"] is False


def test_api_simulate_requires_panel_header_and_is_read_only(
    sim_env: tuple[TestClient, Path, Path],
) -> None:
    client, _, state = sim_env
    body = {"culprit_file": "app/estoque/service.py", "exception_type": "ValueError"}

    assert client.post("/api/simulate", json=body).status_code == 403
    res = client.post("/api/simulate", json=body, headers=PANEL)
    assert res.status_code == 200
    assert res.json()["decision"] == "queued"
    # Read-only: nenhum evento novo salvo no disco.
    assert list((state / "events").glob("*.json")) == []


def test_api_proactive_detail_and_traversal_guard(
    sim_env: tuple[TestClient, Path, Path],
) -> None:
    client, _, _ = sim_env

    ok = client.get("/api/proactive/99-abc123-estoque")
    assert ok.status_code == 200
    data = ok.json()
    assert data["pr_number"] == 99
    assert data["findings"][0]["title"] == "Divisão por zero"

    assert client.get("/api/proactive/inexistente").status_code == 404
    assert client.get("/api/proactive/..%2Fsettings").status_code == 404
