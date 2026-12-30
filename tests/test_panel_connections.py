# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""Painel: configurações salvas, status ao vivo e testes de conexão."""

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from repromend.daemon import alerts, api
from repromend.daemon.settings import SettingsStore
from repromend.daemon.storage import EventStore

KEY = "sk-ant-teste-0000000000000000abcd"
PANEL = {"X-ReproMend-Panel": "1"}


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SettingsStore:
    for env in (
        "LLM_MODEL",
        "ANTHROPIC_API_KEY",
        "GITHUB_TOKEN",
        "GITHUB_REPO",
        "REPROMEND_ALERT_WEBHOOK_URL",
        "REPROMEND_PR_DRY_RUN",
        "REPROMEND_TOKEN",
    ):
        monkeypatch.delenv(env, raising=False)
    settings = SettingsStore(tmp_path / "state" / "settings.json")
    monkeypatch.setattr(api, "settings", settings)
    monkeypatch.setattr(api, "event_store", EventStore(tmp_path / "state"))
    monkeypatch.setattr(alerts, "_lookup", settings.lookup_env)
    monkeypatch.setattr(
        api, "_docker_status", lambda: {"ok": True, "version": "x", "sandbox_containers": 0}
    )
    return settings


@pytest.fixture
def client(store: SettingsStore) -> TestClient:
    return TestClient(api.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 50000))


# --- Armazenamento ---


def test_panel_value_wins_over_environment(
    store: SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_REPO", "dono/do-ambiente")
    assert store.resolve("github_repo") == ("dono/do-ambiente", "ambiente")
    store.update({"github_repo": "dono/do-painel"})
    assert store.resolve("github_repo") == ("dono/do-painel", "painel")
    store.update({"github_repo": ""})
    assert store.resolve("github_repo") == ("dono/do-ambiente", "ambiente")


def test_model_key_falls_back_to_the_provider_variable(
    store: SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    store.update({"llm_model": "anthropic/claude-sonnet-5-5"})
    assert store.resolve("llm_api_key") == (KEY, "ambiente")
    store.update({"llm_model": "openai/gpt-x"})
    assert store.resolve("llm_api_key") == (None, None)


def test_settings_survive_a_restart_and_never_touch_the_environment(store: SettingsStore) -> None:
    store.update({"llm_api_key": KEY, "pr_dry_run": True})
    again = SettingsStore(store.path)
    assert again.get("llm_api_key") == KEY
    assert again.get_bool("pr_dry_run")
    assert KEY not in os.environ.values()
    if os.name == "posix":
        assert store.path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "changes",
    [
        {"github_repo": "sem-barra"},
        {"llm_api_base": "file:///etc/passwd"},
        {"alert_detail": "tudo"},
        {"github_base_branch": "../main"},
        {"llm_api_key": "linha\nnova"},
        {"campo_que_nao_existe": "x"},
    ],
)
def test_invalid_values_are_refused(store: SettingsStore, changes: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        store.update(changes)
    assert not store.path.exists()


# --- API ---


def test_keys_never_go_back_to_the_browser(client: TestClient, store: SettingsStore) -> None:
    store.update({"llm_api_key": KEY, "github_token": "ghp_" + "x" * 36})
    body = client.get("/api/settings").text
    assert KEY not in body and "x" * 36 not in body
    fields = {f["name"]: f for f in client.get("/api/settings").json()["fields"]}
    assert fields["llm_api_key"]["value"] == "…abcd"
    assert fields["llm_api_key"]["source"] == "painel"


def test_saving_needs_the_panel_header(client: TestClient) -> None:
    # Outro site pode mandar um POST/PUT simples para 127.0.0.1, mas não o cabeçalho próprio.
    assert client.put("/api/settings", json={"github_repo": "a/b"}).status_code == 403
    assert client.post("/api/connections/llm/test").status_code == 403
    response = client.put("/api/settings", json={"github_repo": "a/b"}, headers=PANEL)
    assert response.status_code == 200


def test_saving_needs_access_like_the_rest(store: SettingsStore) -> None:
    remote = TestClient(api.app, base_url="http://127.0.0.1:8787", client=("192.168.0.9", 1))
    assert remote.put("/api/settings", json={}, headers=PANEL).status_code == 403


def test_invalid_value_answers_422_with_the_reason(client: TestClient) -> None:
    response = client.put("/api/settings", json={"github_repo": "x"}, headers=PANEL)
    assert response.status_code == 422
    assert "dono/nome" in response.json()["detail"]


def test_status_shows_queue_docker_and_connections(
    client: TestClient, store: SettingsStore
) -> None:
    store.update({"llm_model": "manual/piloto"})
    status = client.get("/api/status").json()
    assert status["jobs"]["running"] == 0 and status["jobs"]["max"] >= 1
    assert status["docker"]["ok"]
    assert status["connections"]["llm"] == {"model": "manual/piloto", "manual": True, "ready": True}
    assert status["connections"]["github"]["mode"] == "rascunho"
    assert status["last_event_at"] is None and status["activity"] == []


def test_llm_test_uses_the_saved_key_and_hides_it_in_errors(
    client: TestClient, store: SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.update({"llm_model": "anthropic/claude-sonnet-5-5", "llm_api_key": KEY})
    seen: dict[str, Any] = {}

    def failing(**kwargs: Any) -> Any:
        seen.update(kwargs)
        raise RuntimeError(f"Incorrect API key provided: {KEY}")

    monkeypatch.setattr(api.litellm, "completion", failing)
    result = client.post("/api/connections/llm/test", headers=PANEL).json()
    assert seen["api_key"] == KEY and seen["timeout"] == 30
    assert not result["ok"] and KEY not in result["message"]

    monkeypatch.setattr(api.litellm, "completion", lambda **kw: SimpleNamespace())
    assert client.post("/api/connections/llm/test", headers=PANEL).json()["ok"]


def test_manual_model_needs_no_call(client: TestClient, store: SettingsStore) -> None:
    store.update({"llm_model": "manual/piloto"})
    assert client.post("/api/connections/llm/test", headers=PANEL).json()["ok"]


def test_alert_test_uses_the_saved_webhook(
    client: TestClient, store: SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not client.post("/api/connections/alerts/test", headers=PANEL).json()["ok"]
    store.update(
        {"alert_webhook_url": "https://hooks.exemplo.com/abc", "alert_token": "segredo-123"}
    )
    sent: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        alerts,
        "send_alert",
        lambda payload, url, token=None: sent.append((url, token)) or (True, "ok"),
    )
    assert client.post("/api/connections/alerts/test", headers=PANEL).json()["ok"]
    assert sent == [("https://hooks.exemplo.com/abc", "segredo-123")]


def test_github_test_without_token_explains(client: TestClient) -> None:
    result = client.post("/api/connections/github/test", headers=PANEL).json()
    assert not result["ok"] and "token" in result["message"]


def test_sdk_info_reports_events(client: TestClient, store: SettingsStore) -> None:
    info = client.get("/api/connections/sdk").json()
    assert info["events_url"] == "http://127.0.0.1:8787/events"
    assert info["last_event_at"] is None and not info["token_required"]
    store.update({"public_url": "https://repromend.exemplo.com"})
    events_dir = api.event_store.events_dir
    (events_dir / "e1.json").write_text(json.dumps({"event_id": "e1"}), encoding="utf-8")
    info = client.get("/api/connections/sdk").json()
    assert info["events_url"] == "https://repromend.exemplo.com/events"
    assert info["events_24h"] == 1


def test_heal_and_pr_use_the_panel_settings(
    tmp_path: Path, store: SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.update({"github_token": "tok-painel-123", "github_repo": "dono/app", "pr_dry_run": True})
    made: list[dict[str, Any]] = []

    class _Creator:
        def __init__(self, **kwargs: Any) -> None:
            made.append(kwargs)

        def create_fix_pr(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(message="ok", pr_url=None)

    monkeypatch.setattr(api, "GitHubPRCreator", _Creator)
    monkeypatch.setattr(api, "STATE_DIR", tmp_path)
    api._open_pr(SimpleNamespace(name="a"), SimpleNamespace(event_id="e"), None, None)  # type: ignore[arg-type]
    assert made[0]["token"] == "tok-painel-123"
    assert made[0]["repo_full_name"] == "dono/app"
    assert made[0]["dry_run"] is True


def test_sdk_install_command_points_to_the_source_folder(client: TestClient) -> None:
    command = client.get("/api/connections/sdk").json()["install_command"]
    root = Path(api.__file__).resolve().parents[3]
    assert command == f'pip install "{root}[sdk]"'
    assert (root / "pyproject.toml").is_file()


def test_model_needs_provider_prefix(store: SettingsStore) -> None:
    with pytest.raises(ValueError, match="provedor/modelo"):
        store.update({"llm_model": "gemini"})
    with pytest.raises(ValueError, match="provedor/modelo"):
        store.update({"llm_model": "/gemini-3.5-flash"})
    store.update({"llm_model": "gemini/gemini-3.5-flash"})
    assert store.get("llm_model") == "gemini/gemini-3.5-flash"


def test_llm_test_shows_a_plain_message_not_the_exception(
    client: TestClient, store: SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.update({"llm_model": "anthropic/claude-sonnet-5-5"})

    class AuthenticationError(Exception):
        pass

    def failing(**_kwargs: Any) -> Any:
        raise AuthenticationError("Traceback (most recent call last): segredo interno")

    monkeypatch.setattr(api.litellm, "completion", failing)
    message = client.post("/api/connections/llm/test", headers=PANEL).json()["message"]
    assert message == "O provedor recusou a chave. Confira a chave e o modelo."


def test_model_name_check_is_fast_on_hostile_input(store: SettingsStore) -> None:
    import time

    started = time.monotonic()
    for hostile in ("0" * 50_000, "a/" + "0" * 50_000, "0" * 25_000 + "/" + "@" * 25_000):
        with pytest.raises(ValueError):
            store.update({"llm_model": hostile})
    assert time.monotonic() - started < 1
    store.update({"llm_model": "gemini/gemini-3.5-flash"})
    store.update({"llm_model": "openrouter/meta-llama/llama-4:free"})


def test_connection_time_does_not_include_loading_litellm(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.settings.update({"llm_model": "gemini/teste", "llm_api_key": "chave-ficticia"})
    clock = [0.0]

    def load() -> SimpleNamespace:
        clock[0] += 20
        return SimpleNamespace(completion=lambda **_: None)

    monkeypatch.setattr(api, "_litellm", load)
    monkeypatch.setattr(api, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    assert api.api_test_llm()["latency_ms"] == 0
