# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Testes: export .patch (`git apply`), memória editável, cooldown e modo manual no painel."""

import json
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from repromend.daemon import api
from repromend.daemon.cooldown import CooldownStore
from repromend.daemon.orchestrator.loop import HealingOutcome
from repromend.daemon.patch_diff import unified_patch
from repromend.daemon.storage import EventStore
from repromend.schemas.events import ErrorEvent

PANEL = {"X-ReproMend-Panel": "1"}
SOURCE = "app/estoque/service.py"
REPRO = "tests/regressions/test_repro_media.py"
BEFORE = "def media(total: int, dias: int) -> float:\n    return total / dias\n"
AFTER = (
    "def media(total: int, dias: int) -> float:\n"
    "    if dias == 0:\n"
    "        return 0.0\n"
    "    return total / dias\n"
)
TEST_CODE = (
    "from app.estoque.service import media\n\ndef test_zero():\n    assert media(10, 0) == 0.0\n"
)


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=teste", "-c", "user.email=teste@exemplo.test"]
    done = subprocess.run(
        ["git", "-C", str(repo), *identity, *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / SOURCE).parent.mkdir(parents=True)
    (root / SOURCE).write_text(BEFORE, encoding="utf-8", newline="\n")
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    return root


@pytest.fixture
def client(git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    scope = git_repo / "agent-scope.yaml"
    scope.write_text(
        "version: 1\n"
        "agents:\n"
        "  - name: estoque\n"
        "    owner_paths: ['app/estoque/**']\n"
        "    test_commands: {unit: 'pytest'}\n",
        encoding="utf-8",
    )
    store = EventStore(tmp_path / "state")
    cooldown = CooldownStore(tmp_path / "state" / "state.db")
    monkeypatch.setattr(api, "REPO_PATH", git_repo)
    monkeypatch.setattr(api, "SCOPE_FILE", scope)
    monkeypatch.setattr(api, "event_store", store)
    monkeypatch.setattr(api, "cooldown_store", cooldown)
    monkeypatch.delenv("REPROMEND_TOKEN", raising=False)
    return TestClient(api.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 50000))


def _seed_incident(event_id: str, patches: dict[str, str] | None = None) -> None:
    api.event_store.save_event(
        ErrorEvent(
            event_id=event_id,
            fingerprint=f"fp-{event_id}",
            exception_type="ZeroDivisionError",
            exception_message="division by zero",
            culprit_file=SOURCE,
            culprit_function="media",
            commit_sha="HEAD",
            frames=[],
        )
    )
    if patches is not None:
        outcome = HealingOutcome(
            status="fixed",
            iterations_used=1,
            repro_test_path=REPRO,
            patches=patches,
        )
        api.event_store.save_outcome(event_id, "estoque", outcome)


def test_unified_patch_applies_cleanly_with_git_apply(git_repo: Path) -> None:
    patch_text = unified_patch(git_repo, "HEAD", {REPRO: TEST_CODE, SOURCE: AFTER}, REPRO)
    assert f"diff --git a/{SOURCE} b/{SOURCE}" in patch_text
    assert f"diff --git a/{REPRO} b/{REPRO}" in patch_text
    assert "new file mode 100644" in patch_text
    # Aplica de verdade com `git apply` no repositório limpo.
    # Em bytes: em modo texto, o Windows troca LF por CRLF e o patch não aplica.
    patch_bytes = patch_text.encode("utf-8")
    proc = subprocess.run(
        ["git", "-C", str(git_repo), "apply", "--check", "-"],
        input=patch_bytes,
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode()
    subprocess.run(["git", "-C", str(git_repo), "apply", "-"], input=patch_bytes, check=True)
    assert (git_repo / SOURCE).read_text(encoding="utf-8") == AFTER
    assert (git_repo / REPRO).read_text(encoding="utf-8") == TEST_CODE


def test_api_incident_patch_download_and_errors(client: TestClient) -> None:
    assert client.get("/api/incidents/missing/patch").status_code == 404
    _seed_incident("evt-no-fix", {})
    assert client.get("/api/incidents/evt-no-fix/patch").status_code == 404

    _seed_incident("evt-fix", {SOURCE: AFTER, REPRO: TEST_CODE})
    res = client.get("/api/incidents/evt-fix/patch")
    assert res.status_code == 200
    assert 'filename="repromend-evt-fix.patch"' in res.headers["content-disposition"]
    assert "+    if dias == 0:" in res.text


def test_agent_memory_crud_and_security(client: TestClient) -> None:
    # Sem cabeçalho anti-CSRF do painel: 403.
    assert client.post("/api/agents/estoque/memory", json={"note": "x"}).status_code == 403
    # Agente inexistente (ou tentativa de traversal): 404.
    missing = client.post("/api/agents/desconhecido/memory", json={"note": "x"}, headers=PANEL)
    assert missing.status_code == 404

    add1 = client.post(
        "/api/agents/estoque/memory",
        json={"note": "  Sempre validar\ndivisor != 0.  "},
        headers=PANEL,
    )
    assert add1.status_code == 201
    assert add1.json()["memory"] == ["Sempre validar divisor != 0."]

    add2 = client.post(
        "/api/agents/estoque/memory",
        json={"note": "Usar Decimal para preço."},
        headers=PANEL,
    )
    assert add2.status_code == 201
    assert len(add2.json()["memory"]) == 2

    # Vazio ou grande demais: 422.
    empty = client.post("/api/agents/estoque/memory", json={"note": "   "}, headers=PANEL)
    assert empty.status_code == 422
    huge = client.post("/api/agents/estoque/memory", json={"note": "a" * 401}, headers=PANEL)
    assert huge.status_code == 422

    # Remover por índice e erro de índice fora do intervalo.
    deleted = client.delete("/api/agents/estoque/memory/0", headers=PANEL)
    assert deleted.status_code == 200
    assert deleted.json()["memory"] == ["Usar Decimal para preço."]
    assert client.delete("/api/agents/estoque/memory/9", headers=PANEL).status_code == 404


def test_cooldown_list_and_clear_endpoints(client: TestClient) -> None:
    assert api.cooldown_store.should_process("fp-a", "estoque", 20) is True
    assert api.cooldown_store.should_process("fp-a", "estoque", 20) is False
    assert api.cooldown_store.should_process("fp-b", "estoque", 20) is True

    listing = client.get("/api/cooldowns").json()["cooldowns"]
    by_fp = {entry["fingerprint"]: entry for entry in listing}
    assert by_fp["fp-a"]["occurrences"] == 2
    assert by_fp["fp-b"]["occurrences"] == 1

    # DELETE exige cabeçalho do painel.
    assert client.delete("/api/cooldowns").status_code == 403

    one = client.delete("/api/cooldowns?fingerprint=fp-a", headers=PANEL)
    assert one.status_code == 200
    assert one.json()["removed"] == 1
    # Agora fp-a pode entrar de novo imediatamente.
    assert api.cooldown_store.should_process("fp-a", "estoque", 20) is True

    all_cleared = client.delete("/api/cooldowns", headers=PANEL)
    assert all_cleared.status_code == 200
    assert all_cleared.json()["removed"] == 2
    assert all_cleared.json()["cooldowns"] == []


def test_cooldown_list_hides_expired_and_removed_agents(client: TestClient) -> None:
    api.SCOPE_FILE.write_text(
        "version: 1\n"
        "agents:\n"
        "  - name: estoque\n"
        "    owner_paths: ['app/estoque/**']\n"
        "    test_commands: {unit: 'pytest'}\n"
        "    guardrails:\n"
        "      cooldown_minutes: 5\n",
        encoding="utf-8",
    )
    assert api.cooldown_store.should_process("fp-active", "estoque", 5) is True
    assert api.cooldown_store.should_process("fp-expired", "estoque", 5) is True
    assert api.cooldown_store.should_process("fp-expired", "estoque", 5) is False
    assert api.cooldown_store.should_process("fp-removed", "other-agent", 5) is True

    now = datetime.now(UTC)
    with closing(sqlite3.connect(api.cooldown_store.db_path)) as conn:
        conn.execute(
            "UPDATE incident_cooldowns SET last_triggered_at = ? WHERE fingerprint = ?",
            ((now - timedelta(minutes=4)).isoformat(), "fp-active"),
        )
        conn.execute(
            "UPDATE incident_cooldowns SET last_triggered_at = ? WHERE fingerprint = ?",
            ((now - timedelta(minutes=6)).isoformat(), "fp-expired"),
        )
        conn.commit()

    listing = client.get("/api/cooldowns").json()["cooldowns"]
    assert {entry["fingerprint"] for entry in listing} == {"fp-active"}

    # Hiding an expired entry must not delete it or its occurrence count.
    stored = {
        entry["fingerprint"]: entry for entry in api.cooldown_store.list_entries(limit=50)
    }
    assert stored["fp-expired"]["occurrences"] == 2
    assert stored["fp-removed"]["occurrences"] == 1


def test_manual_response_submission_via_api(client: TestClient) -> None:
    _seed_incident("evt-man", patches=None)
    # Sem pedido manual pendente: 409.
    assert (
        client.post(
            "/api/incidents/evt-man/manual-response",
            json={"content": '{"ok": true}'},
            headers=PANEL,
        ).status_code
        == 409
    )

    ex_dir = api.event_store.llm_dir / "evt-man"
    ex_dir.mkdir(parents=True)
    (ex_dir / "01-ReproTestProposal.prompt.md").write_text("# Prompt", encoding="utf-8")

    # Sem cabeçalho anti-CSRF: 403.
    assert (
        client.post(
            "/api/incidents/evt-man/manual-response",
            json={"content": '{"test_filename": "test_a.py"}'},
        ).status_code
        == 403
    )
    # JSON quebrado ou não-objeto: 422.
    assert (
        client.post(
            "/api/incidents/evt-man/manual-response",
            json={"content": "{quebrado"},
            headers=PANEL,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/incidents/evt-man/manual-response",
            json={"content": "[1, 2, 3]"},
            headers=PANEL,
        ).status_code
        == 422
    )

    payload = {
        "test_filename": "test_x.py",
        "test_code": "def test_x(): assert True",
        "rationale": "r",
    }
    ok = client.post(
        "/api/incidents/evt-man/manual-response",
        json={"content": json.dumps(payload)},
        headers=PANEL,
    )
    assert ok.status_code == 200
    assert ok.json() == {"ok": True, "exchange": "01-ReproTestProposal"}
    saved = json.loads((ex_dir / "01-ReproTestProposal.response.json").read_text(encoding="utf-8"))
    assert saved == payload
