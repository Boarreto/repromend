# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""Modelos salvos no painel (cada um com a sua chave) e o aviso de repositório errado."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from repromend.daemon import api, cli
from repromend.daemon.preflight import repo_problem
from repromend.daemon.settings import SettingsStore, complete_model_name
from repromend.daemon.storage import EventStore

PANEL = {"X-ReproMend-Panel": "1"}
GEMINI, FLASH_LITE = "gemini/gemini-3.5-flash", "gemini/gemini-3.5-flash-lite"
CLAUDE = "anthropic/claude-sonnet-5-5"
KEY_G, KEY_A = "chave-falsa-gemini-1111", "chave-falsa-claude-2222"
SERVER = "http://10.0.0.9:11434"


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SettingsStore:
    for env in (
        "LLM_MODEL",
        "LLM_API_BASE",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "REPROMEND_TOKEN",
    ):
        monkeypatch.delenv(env, raising=False)
    settings = SettingsStore(tmp_path / "state" / "settings.json")
    monkeypatch.setattr(api, "settings", settings)
    monkeypatch.setattr(api, "event_store", EventStore(tmp_path / "state"))
    return settings


@pytest.fixture
def client(store: SettingsStore) -> TestClient:
    return TestClient(api.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 50000))


def _in_use(store: SettingsStore) -> tuple[str | None, str | None, str | None]:
    return store.get("llm_model"), store.get("llm_api_key"), store.get("llm_api_base")


@pytest.mark.parametrize(
    ("typed", "full"),
    [
        ("gemini-3.5-flash", GEMINI),
        ("models/gemini-3.5-flash", GEMINI),
        ("claude-sonnet-5-5", CLAUDE),
        ("gpt-x", "openai/gpt-x"),
        (GEMINI, GEMINI),
        ("openrouter/google/gemini-3.5-flash:free", "openrouter/google/gemini-3.5-flash:free"),
        ("llama3.1", "llama3.1"),
    ],
)
def test_known_names_get_their_provider(typed: str, full: str) -> None:
    assert complete_model_name(typed) == full


def test_switching_takes_the_key_of_each_model(store: SettingsStore) -> None:
    store.save_model(GEMINI, KEY_G)
    store.save_model(CLAUDE, KEY_A)
    store.activate_model(GEMINI)
    assert _in_use(store) == (GEMINI, KEY_G, None)
    store.activate_model(CLAUDE)
    assert _in_use(store) == (CLAUDE, KEY_A, None)
    assert _in_use(SettingsStore(store.path)) == (CLAUDE, KEY_A, None)
    SettingsStore(store.path).activate_model(GEMINI)
    assert _in_use(SettingsStore(store.path)) == (GEMINI, KEY_G, None)


def test_saving_does_not_change_the_model_in_use(store: SettingsStore) -> None:
    store.update({"llm_model": CLAUDE, "llm_api_key": KEY_A})
    store.save_model(GEMINI, KEY_G)
    assert _in_use(store) == (CLAUDE, KEY_A, None)


def test_same_provider_shares_the_key_only_on_the_same_server(store: SettingsStore) -> None:
    store.save_model(GEMINI, KEY_G)
    store.save_model(FLASH_LITE)
    assert store.model_access(FLASH_LITE).api_key == KEY_G
    store.save_model("gemini/outro", None, SERVER)
    assert store.model_access("gemini/outro").api_key is None
    store.save_model(CLAUDE)
    assert store.model_access(CLAUDE).api_key is None


def test_changing_the_provider_by_the_old_route_drops_the_old_key(store: SettingsStore) -> None:
    store.update({"llm_model": GEMINI, "llm_api_key": KEY_G})
    store.update({"llm_model": CLAUDE})
    assert _in_use(store) == (CLAUDE, None, None)
    store.update({"llm_model": GEMINI})
    assert _in_use(store) == (GEMINI, KEY_G, None)


def test_new_key_for_the_model_in_use_counts_at_once(store: SettingsStore) -> None:
    store.save_model(GEMINI, KEY_G)
    store.activate_model(GEMINI)
    store.save_model(GEMINI, "chave-falsa-nova-3333")
    assert store.get("llm_api_key") == "chave-falsa-nova-3333"


def test_settings_file_from_before_the_list_still_works(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"llm_model": GEMINI, "llm_api_key": KEY_G}), encoding="utf-8")
    old = SettingsStore(path)
    assert [m["model"] for m in old.models_view()] == [GEMINI]
    old.save_model(CLAUDE, KEY_A)
    old.activate_model(CLAUDE)
    old.activate_model(GEMINI)
    assert _in_use(old) == (GEMINI, KEY_G, None)


def test_damaged_list_is_ignored(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({"llm_models": ["x", {"model": 1}, {"model": GEMINI, "api_key": 5}]}),
        encoding="utf-8",
    )
    assert SettingsStore(path).model_access(GEMINI).api_key is None


def test_model_from_the_environment_can_be_chosen_again(
    store: SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_MODEL", "ollama_chat/llama3.1")
    monkeypatch.setenv("LLM_API_BASE", SERVER)
    store.save_model(GEMINI, KEY_G)
    store.activate_model(GEMINI)
    # A chave do Gemini não pode ir para o servidor do Ollama.
    assert _in_use(store) == (GEMINI, KEY_G, None)
    store.activate_model("ollama_chat/llama3.1")
    assert _in_use(store) == ("ollama_chat/llama3.1", None, SERVER)


def test_model_in_use_cannot_be_removed(store: SettingsStore) -> None:
    store.save_model(GEMINI, KEY_G)
    store.save_model(CLAUDE, KEY_A)
    store.activate_model(CLAUDE)
    with pytest.raises(ValueError, match="em uso"):
        store.remove_model(CLAUDE)
    store.remove_model(GEMINI)
    assert not store.has_model(GEMINI)
    assert KEY_G not in store.path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="lista"):
        store.activate_model(GEMINI)


def test_api_saves_switches_and_never_returns_a_key(client: TestClient) -> None:
    saved = client.post(
        "/api/models", json={"model": "gemini-3.5-flash", "api_key": KEY_G}, headers=PANEL
    )
    assert saved.json()["saved_model"] == GEMINI
    used = client.post("/api/models/activate", json={"model": GEMINI}, headers=PANEL)
    assert [m["model"] for m in used.json()["models"] if m["active"]] == [GEMINI]
    info = client.get("/api/info")
    assert info.json()["models"][0]["key"] == "…1111"
    for response in (saved, used, info, client.get("/api/settings")):
        assert KEY_G not in response.text


@pytest.mark.parametrize("route", ["/api/models", "/api/models/activate", "/api/models/remove"])
def test_model_routes_need_the_panel_header_and_a_known_model(
    client: TestClient, route: str
) -> None:
    assert client.post(route, json={"model": GEMINI}).status_code == 403
    response = client.post(route, json={"model": "sem provedor"}, headers=PANEL)
    assert response.status_code == 422


def test_a_saved_model_can_be_tested_before_switching(
    client: TestClient, store: SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.update({"llm_model": CLAUDE, "llm_api_key": KEY_A})
    store.save_model(GEMINI, KEY_G)
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        api.litellm, "completion", lambda **kw: calls.append(kw) or SimpleNamespace()
    )
    url = "/api/connections/llm/test"
    assert client.post(url, json={"model": GEMINI}, headers=PANEL).json()["ok"]
    assert (calls[0]["model"], calls[0]["api_key"]) == (GEMINI, KEY_G)
    assert _in_use(store) == (CLAUDE, KEY_A, None)
    unknown = client.post(url, json={"model": "gemini/outro"}, headers=PANEL)
    assert unknown.status_code == 422 and len(calls) == 1


def test_keys_of_models_not_in_use_stay_out_of_the_log(
    client: TestClient,
    store: SettingsStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store.update({"llm_model": CLAUDE, "llm_api_key": KEY_A})
    store.save_model(GEMINI, KEY_G)

    def failing(**_: Any) -> Any:
        raise RuntimeError(f"chave recusada: {KEY_G}")

    monkeypatch.setattr(api.litellm, "completion", failing)
    client.post("/api/connections/llm/test", json={"model": GEMINI}, headers=PANEL)
    assert "chave recusada" in caplog.text and KEY_G not in caplog.text


# --- Aviso de repositório errado ---

SCOPE = """\
version: 1
sandbox: {base_image: "x:dev"}
agents:
  - name: estoque
    owner_paths: ["app/**"]
    test_commands: {unit: "pytest -q", repro_dir: "tests/regressions"}
"""


def test_repo_problem_says_what_is_missing(tmp_path: Path) -> None:
    repo, scope = tmp_path / "app", tmp_path / "app" / "agent-scope.yaml"

    def message() -> str:
        problem = repo_problem(repo, scope)
        assert problem and problem["action"]
        return problem["message"]

    assert "não existe" in message()
    repo.mkdir()
    assert "Git" in message()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, timeout=30)
    assert "Falta o agent-scope.yaml" in message()
    scope.write_text("a: [1\n", encoding="utf-8")
    assert "tem um erro" in message()
    scope.write_text(SCOPE, encoding="utf-8")
    assert repo_problem(repo, scope) is None


def test_broken_scope_file_does_not_break_the_panel(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = tmp_path / "agent-scope.yaml"
    scope.write_text("a: [1\n", encoding="utf-8")
    monkeypatch.setattr(api, "SCOPE_FILE", scope)
    monkeypatch.setattr(
        api, "_docker_status", lambda: {"ok": True, "version": "x", "sandbox_containers": 0}
    )
    assert client.get("/api/info").json()["agents"] == []
    assert client.get("/api/status").json()["repo_problem"]


def test_serve_warns_on_the_terminal_and_still_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[Any] = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda *a, **kw: started.append(kw))
    monkeypatch.delenv("REPROMEND_TOKEN", raising=False)
    monkeypatch.delenv("REPROMEND_SCOPE_FILE", raising=False)
    monkeypatch.setenv("REPROMEND_REPO_PATH", str(tmp_path / "nada"))
    result = CliRunner().invoke(cli.app, ["serve"])
    assert result.exit_code == 0 and len(started) == 1
    assert "não existe" in result.output and "repromend serve --repo" in result.output
