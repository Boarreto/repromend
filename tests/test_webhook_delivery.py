# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""Webhooks recebidos: segredo salvo no painel, registro de entregas e teste pelo painel."""

import hashlib
import hmac
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from repromend.daemon import alerts, api
from repromend.daemon.settings import SettingsStore
from repromend.daemon.webhook_log import MAX_DELIVERIES, WebhookLog

PANEL = {"X-ReproMend-Panel": "1"}
SECRET = "segredo-ficticio-do-github"


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    for name in (api.GITHUB_WEBHOOK_SECRET_ENV, api.SENTRY_WEBHOOK_SECRET_ENV, "REPROMEND_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(api, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(api, "settings", SettingsStore(tmp_path / "state" / "settings.json"))
    return TestClient(api.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 40000))


def _github(client: TestClient, body: bytes, event: str, secret: str = SECRET) -> httpx.Response:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post(
        api.GITHUB_WEBHOOK_PATH,
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": event,
            "X-Hub-Signature-256": f"sha256={digest}",
        },
    )


def _pull_request() -> bytes:
    pull = {"number": 7, "title": "x", "base": {"sha": "a" * 40}, "head": {"sha": "b" * 40}}
    return json.dumps(
        {
            "action": "opened",
            "number": 7,
            "pull_request": pull,
            "repository": {"full_name": "eu/loja"},
        }
    ).encode()


def test_secret_saved_on_the_panel_turns_the_webhook_on(client: TestClient) -> None:
    assert _github(client, b"{}", "ping").status_code == 404
    saved = client.put("/api/settings", json={"github_webhook_secret": SECRET}, headers=PANEL)
    assert saved.status_code == 200 and SECRET not in saved.text
    assert _github(client, b"{}", "ping").status_code == 200
    info = client.get("/api/connections/webhooks").json()
    assert info["github"]["enabled"] and not info["sentry"]["enabled"]
    assert info["github"]["url"] == "http://127.0.0.1:8787/webhooks/github"
    assert SECRET not in json.dumps(info)


def test_wrong_secret_is_counted_but_not_listed(client: TestClient) -> None:
    api.settings.update({"github_webhook_secret": SECRET})
    assert _github(client, b"{}", "ping", secret="outro").status_code == 401
    info = client.get("/api/connections/webhooks").json()["github"]
    assert info["deliveries"] == [] and info["rejected"]["count"] == 1


@pytest.mark.parametrize("fails", [True, False])
def test_the_panel_shows_how_the_audit_ended(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    api.settings.update({"github_webhook_secret": SECRET})

    def audit(**_: Any) -> str:
        if fails:
            raise RuntimeError(f"git fetch falhou com {SECRET}")
        return "1 agente(s), 0 achado(s) provado(s)."

    monkeypatch.setattr(api, "_audit_pr_background", audit)
    assert _github(client, _pull_request(), "pull_request").status_code == 202
    [delivery] = client.get("/api/connections/webhooks").json()["github"]["deliveries"]
    assert delivery["result"] == ("error" if fails else "done")
    assert delivery["detail"].startswith("PR #7: ") and SECRET not in delivery["detail"]


def test_panel_test_sends_signed_deliveries(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forward(url: str, **kwargs: Any) -> httpx.Response:
        kwargs.pop("timeout")
        return client.post(url, **kwargs)

    monkeypatch.setattr(api.httpx, "post", forward)
    run = lambda: client.post("/api/connections/webhooks/test", headers=PANEL).json()  # noqa: E731
    assert not run()["ok"]
    api.settings.update({"github_webhook_secret": SECRET, "sentry_webhook_secret": "outro-segredo"})
    result = run()
    assert result["ok"] and "GitHub: HTTP 200; Sentry: HTTP 202." in result["message"]


def test_log_keeps_the_latest_of_each_source_and_survives_a_restart(tmp_path: Path) -> None:
    log = WebhookLog(tmp_path / "webhooks.json")
    log.record("sentry", "error", "queued")
    for number in range(MAX_DELIVERIES + 5):
        log.record("github", "pull_request", "queued", f"PR #{number}")
    again = WebhookLog(tmp_path / "webhooks.json")
    assert len(again.view("sentry")["deliveries"]) == 1
    github = again.view("github")["deliveries"]
    assert len(github) == MAX_DELIVERIES
    assert github[0]["detail"] == f"PR #{MAX_DELIVERIES + 4}"


def test_no_delivery_stays_in_progress_after_a_restart(tmp_path: Path) -> None:
    log = WebhookLog(tmp_path / "webhooks.json")
    log.record("github", "pull_request", "queued", "PR #1")
    log.record("github", "pull_request", "done", "PR #2")
    log.record("sentry", "error", "queued")
    again = WebhookLog(tmp_path / "webhooks.json")
    again.close_unfinished()
    for reader in (again, WebhookLog(tmp_path / "webhooks.json")):
        results = [item["result"] for item in reader.view("github")["deliveries"]]
        assert results == ["done", "interrupted"]
        assert reader.view("sentry")["deliveries"][0]["result"] == "incident"


def test_daemon_closes_unfinished_deliveries_when_it_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api, "_remove_sandbox_leftovers", lambda: None)
    monkeypatch.setattr(api, "RESUME_ON_START", False)
    api.webhook_log.record("github", "pull_request", "queued", "PR #1")
    with TestClient(api.app):
        assert api.webhook_log.view("github")["deliveries"][0]["result"] == "interrupted"


def test_sentry_delivery_points_to_its_incident(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.settings.update({"sentry_webhook_secret": SECRET})
    monkeypatch.setattr(
        api, "enqueue_error_event", lambda event, *_, **__: {"status": "queued", "event_id": "e1"}
    )
    frame = {"filename": "app/a.py", "function": "f", "lineno": 1, "in_app": True}
    error = {
        "event_id": "a" * 32,
        "exception": {"values": [{"type": "KeyError", "stacktrace": {"frames": [frame]}}]},
    }
    body = json.dumps({"action": "created", "data": {"error": error}}).encode()
    digest = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    headers = {"Sentry-Hook-Resource": "error", "Sentry-Hook-Signature": digest}
    response = client.post(api.SENTRY_WEBHOOK_PATH, content=body, headers=headers)
    assert response.status_code == 202
    [delivery] = client.get("/api/connections/webhooks").json()["sentry"]["deliveries"]
    assert (delivery["result"], delivery["event_id"]) == ("incident", "e1")


def test_log_ignores_a_damaged_file(tmp_path: Path) -> None:
    (tmp_path / "webhooks.json").write_text('[1, {"source": "x"}, ', encoding="utf-8")
    assert WebhookLog(tmp_path / "webhooks.json").view("github")["deliveries"] == []


def test_commit_already_in_the_repository_needs_no_fetch(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        command = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t.test"]
        return subprocess.run(
            [*command, *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "a")
    api._git_fetch_commit(tmp_path, git("rev-parse", "HEAD"))  # sem remoto e sem erro
    with pytest.raises(RuntimeError, match="git fetch"):
        api._git_fetch_commit(tmp_path, "0" * 39 + "1")


# --- Alertas enviados ---


def _receiver(
    monkeypatch: pytest.MonkeyPatch, answers: list[int | Exception]
) -> tuple[list[dict[str, Any]], list[float]]:
    bodies: list[dict[str, Any]] = []
    waits: list[float] = []

    def post(_url: str, json: dict[str, Any], **_: Any) -> httpx.Response:
        bodies.append(json)
        answer = answers[len(bodies) - 1]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer)

    monkeypatch.setattr(alerts.httpx, "post", post)
    monkeypatch.setattr(alerts.time, "sleep", waits.append)
    return bodies, waits


@pytest.mark.parametrize(
    ("answers", "ok", "calls"),
    [
        ([503, httpx.ConnectError("x"), 200], True, 3),
        ([429, 200], True, 2),
        ([500, 500, 500], False, 3),
        ([404], False, 1),
    ],
)
def test_alert_retries_only_what_may_pass(
    monkeypatch: pytest.MonkeyPatch, answers: list[int | Exception], ok: bool, calls: int
) -> None:
    bodies, waits = _receiver(monkeypatch, answers)
    result, _ = alerts.send_alert({"text": "a"}, "https://x.test", retry_waits=(2.0, 10.0))
    assert (result, len(bodies)) == (ok, calls)
    assert waits == [2.0, 10.0][: calls - 1]


def test_each_receiver_gets_its_own_format() -> None:
    payload = {"kind": "fixed", "text": "Erro <!channel> " + "x" * 3000}
    slack = alerts.body_for("https://hooks.slack.com/services/a", payload)
    assert list(slack) == ["text"] and "<!channel>" not in slack["text"]
    discord = alerts.body_for("https://discord.com/api/webhooks/1/a", payload)
    assert len(discord["content"]) == 2000 and discord["allowed_mentions"] == {"parse": []}
    # Um endereço parecido não é o Discord: recebe o JSON completo.
    assert alerts.body_for("https://discord.com.exemplo.test/a", payload) is payload


def test_autostarted_daemon_waits_for_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter([{"ok": False}, {"ok": False}, {"ok": True}])
    waits: list[float] = []
    asked: Callable[[], dict[str, Any]] = lambda: next(answers)  # noqa: E731
    monkeypatch.setattr(api, "_docker_status", asked)
    monkeypatch.setattr(api, "STARTED_AT", api.time.time())
    monkeypatch.setattr(api.time, "sleep", waits.append)
    monkeypatch.delenv(api.AUTOSTARTED_ENV, raising=False)
    api._wait_for_docker()
    assert waits == []
    monkeypatch.setenv(api.AUTOSTARTED_ENV, "1")
    api._wait_for_docker()
    assert len(waits) == 2
