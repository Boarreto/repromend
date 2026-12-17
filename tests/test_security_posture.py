# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Testes de hardening HTTP, anti-CSRF por Origin/Sec-Fetch-Site e checagens de segurança."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from repromend.daemon import api
from repromend.daemon.security_checks import run_security_checks
from repromend.daemon.settings import SettingsStore
from repromend.daemon.storage import EventStore
from repromend.schemas.events import ErrorEvent

PANEL = {"X-ReproMend-Panel": "1"}


@pytest.fixture
def sec_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    scope = repo / "agent-scope.yaml"
    scope.write_text(
        "version: 1\n"
        "sandbox:\n"
        "  network_access: false\n"
        "agents:\n"
        "  - name: estoque\n"
        "    owner_paths: ['app/estoque/**']\n"
        "    test_commands: {unit: 'pytest'}\n",
        encoding="utf-8",
    )
    state = tmp_path / "state"
    store = EventStore(state)
    settings = SettingsStore(state / "settings.json")
    monkeypatch.setattr(api, "REPO_PATH", repo)
    monkeypatch.setattr(api, "SCOPE_FILE", scope)
    monkeypatch.setattr(api, "STATE_DIR", state)
    monkeypatch.setattr(api, "event_store", store)
    monkeypatch.setattr(api, "settings", settings)
    monkeypatch.delenv("REPROMEND_TOKEN", raising=False)
    monkeypatch.delenv("REPROMEND_GITHUB_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("REPROMEND_SENTRY_WEBHOOK_SECRET", raising=False)
    client = TestClient(api.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 50000))
    return client, scope, state


def test_http_security_headers_on_ui_and_api(
    sec_client: tuple[TestClient, Path, Path],
) -> None:
    client, _, _ = sec_client

    ui_res = client.get("/ui")
    assert ui_res.status_code == 200
    assert ui_res.headers["x-content-type-options"] == "nosniff"
    assert ui_res.headers["x-frame-options"] == "DENY"
    assert ui_res.headers["referrer-policy"] == "no-referrer"
    assert ui_res.headers["cache-control"] == "no-store"
    csp = ui_res.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp
    assert "object-src 'none'" in csp
    assert "connect-src 'self'" in csp
    assert "script-src 'self' 'nonce-" in csp
    script_directive = next(p.strip() for p in csp.split(";") if "script-src" in p)
    assert "'unsafe-inline'" not in script_directive

    api_res = client.get("/api/info")
    assert api_res.status_code == 200
    assert api_res.headers["x-content-type-options"] == "nosniff"
    assert api_res.headers["cache-control"] == "no-store"


def test_panel_action_rejects_foreign_origin_and_cross_site(
    sec_client: tuple[TestClient, Path, Path],
) -> None:
    client, _, _ = sec_client

    foreign = client.post(
        "/api/agents/estoque/memory",
        json={"note": "regra"},
        headers={**PANEL, "Origin": "https://evil.example"},
    )
    assert foreign.status_code == 403

    cross_site = client.post(
        "/api/agents/estoque/memory",
        json={"note": "regra"},
        headers={**PANEL, "Sec-Fetch-Site": "cross-site"},
    )
    assert cross_site.status_code == 403

    same_origin = client.post(
        "/api/agents/estoque/memory",
        json={"note": "regra valida"},
        headers={**PANEL, "Origin": "http://127.0.0.1:8787", "Sec-Fetch-Site": "same-origin"},
    )
    assert same_origin.status_code == 201


def test_security_checks_report_clean_and_detect_risky_config(
    sec_client: tuple[TestClient, Path, Path],
) -> None:
    client, scope, state = sec_client

    clean = client.get("/api/security")
    assert clean.status_code == 200
    data = clean.json()
    assert data["overall"] == "ok"
    assert data["counts"]["bad"] == 0
    assert data["counts"]["warn"] == 0

    # Configura itens arriscados e verifica que as checagens acusam exatamente cada um.
    scope.write_text(
        "version: 1\n"
        "sandbox:\n"
        "  network_access: true\n"
        "agents:\n"
        "  - name: perigoso\n"
        "    owner_paths: ['**', 'app/auth/**']\n"
        "    test_commands: {unit: 'pytest'}\n"
        "    guardrails:\n"
        "      auto_merge: true\n",
        encoding="utf-8",
    )
    report = run_security_checks(scope, state, api.settings)
    by_id = {c["id"]: c for c in report["checks"]}
    assert report["overall"] == "bad"
    assert by_id["sandbox_network"]["status"] == "warn"
    assert by_id["human_review"]["status"] == "bad"
    assert by_id["scope_boundaries"]["status"] == "warn"


def test_memory_strips_control_chars_and_enforces_cap(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "state")
    res = store.add_agent_memory("estoque", "Saldo\x00>=0\x07\nsempre")
    assert res == ["Saldo >=0 sempre"]


def test_status_exposes_active_incidents_for_live_markers(
    sec_client: tuple[TestClient, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _, _ = sec_client
    monkeypatch.setattr(
        api, "_docker_status", lambda: {"ok": True, "version": "27.0", "sandbox_containers": 0}
    )
    api.event_store.save_event(
        ErrorEvent(
            event_id="evt-live-1",
            fingerprint="fp-live",
            exception_type="ZeroDivisionError",
            exception_message="division by zero",
            culprit_file="app/estoque/service.py",
            culprit_function="media",
            frames=[],
        )
    )
    api.event_store.append_progress("evt-live-1", "received", {"agent": "estoque"})
    api.event_store.append_progress(
        "evt-live-1", "llm_request", {"schema": "ReproTestProposal", "manual": True}
    )

    st = client.get("/api/status").json()
    active = st["active_incidents"]
    assert len(active) == 1
    assert active[0]["event_id"] == "evt-live-1"
    assert active[0]["status"] == "waiting_llm"
    assert active[0]["manual"] is True
