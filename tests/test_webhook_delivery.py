# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""Webhooks recebidos: segredo salvo no painel, registro de entregas e teste pelo painel."""

import hashlib
import hmac
import json
import subprocess
import threading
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


def test_log_ignores_a_damaged_file(tmp_path: Path) -> None:
    (tmp_path / "webhooks.json").write_text('[1, {"source": "x"}, ', encoding="utf-8")
    assert WebhookLog(tmp_path / "webhooks.json").view("github")["deliveries"] == []


def test_sentry_delivery_records_incident_with_event_id(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentry_secret = "segredo-ficticio-do-sentry"
    api.settings.update({"sentry_webhook_secret": sentry_secret})
    monkeypatch.setattr(
        api,
        "enqueue_error_event",
        lambda event, _bg, external_adapter=False: {
            "status": "queued",
            "agent": "pagamentos",
            "event_id": event.event_id,
        },
    )
    body = json.dumps(
        {
            "action": "created",
            "data": {
                "event": {
                    "event_id": "evt-sentry-111",
                    "culprit": "app/checkout.py",
                    "exception": {
                        "values": [
                            {
                                "type": "ZeroDivisionError",
                                "value": "division by zero",
                                "stacktrace": {
                                    "frames": [
                                        {
                                            "filename": "app/checkout.py",
                                            "function": "total",
                                            "lineno": 12,
                                            "in_app": True,
                                        }
                                    ]
                                },
                            }
                        ]
                    },
                }
            },
        }
    ).encode()
    digest = hmac.new(sentry_secret.encode(), body, hashlib.sha256).hexdigest()
    resp = client.post(
        api.SENTRY_WEBHOOK_PATH,
        content=body,
        headers={
            "Content-Type": "application/json",
            "Sentry-Hook-Resource": "event_alert",
            "Sentry-Hook-Signature": digest,
        },
    )
    assert resp.status_code == 202, resp.text
    [delivery] = client.get("/api/connections/webhooks").json()["sentry"]["deliveries"]
    assert delivery["result"] == "incident"
    assert delivery["event_id"] == "evt-sentry-111"
    assert "ZeroDivisionError" in delivery["detail"]


def test_unfinished_github_deliveries_are_marked_interrupted_on_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_path = tmp_path / "webhooks.json"
    before = WebhookLog(log_path)
    before.record("github", "pull_request", "done", "PR #1: ok")
    before.record("github", "pull_request", "queued", "PR #2")

    restarted = WebhookLog(log_path)
    monkeypatch.setattr(api, "webhook_log", restarted)
    monkeypatch.setattr(api, "_remove_sandbox_leftovers", lambda: None)
    monkeypatch.setattr(api, "RESUME_ON_START", False)
    with TestClient(api.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 40000)) as tc:
        deliveries = tc.get("/api/connections/webhooks").json()["github"]["deliveries"]
    by_detail = {item["detail"]: item["result"] for item in deliveries}
    assert by_detail == {"PR #2": "interrupted", "PR #1: ok": "done"}
    # Persisted on disk so a subsequent restart sees the interrupted state too.
    persisted = {
        item["detail"]: item["result"] for item in WebhookLog(log_path).view("github")["deliveries"]
    }
    assert persisted == {"PR #2": "interrupted", "PR #1: ok": "done"}


def test_old_sentry_delivery_is_not_called_interrupted(tmp_path: Path) -> None:
    log = WebhookLog(tmp_path / "webhooks.json")
    log.record("sentry", "error", "queued")
    log.mark_interrupted()
    assert log.view("sentry")["deliveries"][0]["result"] == "incident"


def test_interrupted_pr_audit_resumes_once_without_duplicate_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from repromend.daemon.vcs import pr_commenter
    from repromend.schemas.proactive import ProactiveFinding, ProactiveReport

    log_path = tmp_path / "webhooks.json"
    before = WebhookLog(log_path)
    audit_payload = {
        "base_sha": "a" * 40,
        "head_sha": "b" * 40,
        "pr_number": 42,
        "repo_full_name": "acme/shop",
        "title": "Fix checkout",
    }
    delivery_id = before.record("github", "pull_request", "queued", "PR #42", audit=audit_payload)

    # Simulate an existing comment left by a previous run before the daemon stopped.
    class _FakeComment:
        def __init__(self, body: str) -> None:
            self.body = body
            self.edits = 0
            self.html_url = "https://github.com/acme/shop/pull/42#issuecomment-1"

        def edit(self, body: str) -> None:
            self.body = body
            self.edits += 1

    existing = _FakeComment(f"{pr_commenter.comment_marker('checkout')}\nold body")

    class _FakePull:
        def __init__(self) -> None:
            self.comments = [existing]
            self.created = 0

        def get_issue_comments(self) -> list[_FakeComment]:
            return list(self.comments)

        def create_issue_comment(self, body: str) -> _FakeComment:
            self.created += 1
            c = _FakeComment(body)
            self.comments.append(c)
            return c

    pull = _FakePull()
    monkeypatch.setattr(pr_commenter, "_get_pull", lambda _tok, _repo, _num: pull)
    monkeypatch.setattr(api, "_wait_for_docker", lambda: None)

    ran_audits: list[dict[str, Any]] = []

    def fake_audit(**kwargs: Any) -> str:
        ran_audits.append(kwargs)
        report = ProactiveReport(
            agent_name="checkout",
            pr_number=kwargs["pr_number"],
            base_sha=kwargs["base_sha"],
            head_sha=kwargs["head_sha"],
            status="findings",
            summary="1 achado provado.",
            findings=[
                ProactiveFinding(
                    kind="edge_case",
                    title="Zero division",
                    file="app/checkout.py",
                    evidence="ZeroDivisionError: division by zero",
                )
            ],
        )
        pr_commenter.post_report(
            report,
            token="ghp_test",
            repo=kwargs["repo_full_name"],
            dry_run=False,
            drafts_dir=tmp_path / "drafts",
        )
        return "1 agente(s), 1 achado(s) provado(s)."

    restarted = WebhookLog(log_path)
    monkeypatch.setattr(api, "webhook_log", restarted)
    monkeypatch.setattr(api, "event_store", api.EventStore(tmp_path / "events"))
    monkeypatch.setattr(api, "_audit_pr_background", fake_audit)
    monkeypatch.setattr(api, "_remove_sandbox_leftovers", lambda: None)
    monkeypatch.setattr(api, "RESUME_ON_START", True)

    restarted.mark_interrupted()
    assert api.resume_pending_audits() == [delivery_id]
    assert ran_audits == [audit_payload]
    assert pull.created == 0
    assert existing.edits == 1
    [delivery] = WebhookLog(log_path).view("github")["deliveries"]
    assert delivery["result"] == "done"
    assert "audit" not in delivery and "resumed" not in delivery

    # A second crash during a retried audit must NOT trigger a second retry.
    crash_log_path = tmp_path / "crash_webhooks.json"
    crash_log = WebhookLog(crash_log_path)
    crash_id = crash_log.record("github", "pull_request", "queued", "PR #99", audit=audit_payload)
    crash_log.mark_interrupted()
    assert [cid for cid, _ in crash_log.resumable_audits()] == [crash_id]
    assert crash_log.claim_resumed_audit(crash_id) is True
    # Simulate daemon dying mid-retry before update("done"): reloaded log marks it interrupted.
    after_second_crash = WebhookLog(crash_log_path)
    after_second_crash.mark_interrupted()
    assert after_second_crash.resumable_audits() == []
    assert after_second_crash.view("github")["deliveries"][0]["result"] == "interrupted"


def test_interrupted_pr_audit_skipped_when_newer_commit_received_or_resume_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_path = tmp_path / "webhooks.json"
    log = WebhookLog(log_path)
    old_audit = {
        "base_sha": "a" * 40,
        "head_sha": "1" * 40,
        "pr_number": 7,
        "repo_full_name": "acme/shop",
        "title": "PR 7",
    }
    new_audit = {**old_audit, "head_sha": "2" * 40}
    other_audit = {**old_audit, "pr_number": 8, "head_sha": "3" * 40}
    log.record("github", "pull_request", "queued", "PR #7", audit=old_audit)
    log.record("github", "pull_request", "done", "PR #7: ok", audit=new_audit)
    id_other = log.record("github", "pull_request", "queued", "PR #8", audit=other_audit)

    # With RESUME_ON_START=False, startup marks interrupted but runs no audits.
    restarted_off = WebhookLog(log_path)
    ran: list[int] = []
    monkeypatch.setattr(api, "webhook_log", restarted_off)
    monkeypatch.setattr(api, "_remove_sandbox_leftovers", lambda: None)
    monkeypatch.setattr(api, "RESUME_ON_START", False)
    monkeypatch.setattr(api, "_audit_pr_background", lambda **kw: ran.append(kw["pr_number"]) or "")
    with TestClient(api.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 40000)):
        pass
    assert ran == []

    # When resuming, PR #7's older interrupted commit is skipped, while PR #8 runs.
    monkeypatch.setattr(api, "_wait_for_docker", lambda: None)
    assert api.resume_pending_audits() == [id_other]
    assert ran == [8]
    by_detail = {
        item["detail"]: item["result"] for item in restarted_off.view("github")["deliveries"]
    }
    assert by_detail["PR #7: substituído por commit mais novo."] == "ignored"
    assert by_detail["PR #8: "] == "done"


def test_resumed_pr_audit_shares_job_slot_limit_with_error_cycles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = WebhookLog(tmp_path / "webhooks.json")
    log.record(
        "github",
        "pull_request",
        "queued",
        "PR #15",
        audit={
            "base_sha": "a" * 40,
            "head_sha": "b" * 40,
            "pr_number": 15,
            "repo_full_name": "acme/shop",
            "title": "PR 15",
        },
    )
    log.mark_interrupted()
    slot = threading.BoundedSemaphore(1)
    assert slot.acquire(blocking=False)  # simulate an error cycle holding the single job slot
    started = threading.Event()
    finished = threading.Event()

    monkeypatch.setattr(api, "webhook_log", log)
    monkeypatch.setattr(api, "_job_slots", slot)
    monkeypatch.setattr(api, "_wait_for_docker", lambda: None)

    def fake_audit(**_kw: Any) -> str:
        started.set()
        return "ok"

    monkeypatch.setattr(api, "_audit_pr_background", fake_audit)

    def worker() -> None:
        api.resume_pending_audits()
        finished.set()

    t = threading.Thread(target=worker)
    t.start()
    assert not started.wait(0.15)  # blocked while the error cycle holds the slot
    slot.release()
    assert finished.wait(5)
    t.join(timeout=5)
    assert started.is_set()


def test_audits_that_never_started_keep_their_retry_after_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_path = tmp_path / "webhooks.json"
    log = WebhookLog(log_path)
    ids = [
        log.record(
            "github",
            "pull_request",
            "queued",
            f"PR #{pr}",
            audit={
                "base_sha": "a" * 40,
                "head_sha": f"{pr:040x}",
                "pr_number": pr,
                "repo_full_name": "acme/shop",
                "title": f"PR {pr}",
            },
        )
        for pr in (10, 11, 12)
    ]

    # First restart: daemon crashes while PR #10 is running; PR #11 and #12 never got a slot.
    first_restart = WebhookLog(log_path)
    first_restart.mark_interrupted()
    monkeypatch.setattr(api, "webhook_log", first_restart)
    monkeypatch.setattr(api, "_wait_for_docker", lambda: None)

    class SimulatedStop(BaseException):
        pass

    def crash_on_first(**kwargs: Any) -> str:
        if kwargs["pr_number"] == 10:
            raise SimulatedStop
        return "ok"

    monkeypatch.setattr(api, "_audit_pr_background", crash_on_first)
    with pytest.raises(SimulatedStop):
        api.resume_pending_audits()

    # Second restart: PR #10 already used its retry, while PR #11 and #12 run.
    second_restart = WebhookLog(log_path)
    second_restart.mark_interrupted()
    monkeypatch.setattr(api, "webhook_log", second_restart)
    ran: list[int] = []
    monkeypatch.setattr(
        api, "_audit_pr_background", lambda **kw: ran.append(kw["pr_number"]) or "ok"
    )

    assert api.resume_pending_audits() == ids[1:]
    assert ran == [11, 12]
    results = {
        item["id"]: item["result"] for item in WebhookLog(log_path).view("github")["deliveries"]
    }
    assert results == {ids[0]: "interrupted", ids[1]: "done", ids[2]: "done"}


def test_old_interrupted_pr_audit_is_not_resumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta

    log_path = tmp_path / "webhooks.json"
    log = WebhookLog(log_path)
    old_id = log.record(
        "github",
        "pull_request",
        "queued",
        "PR #50",
        audit={
            "base_sha": "a" * 40,
            "head_sha": "b" * 40,
            "pr_number": 50,
            "repo_full_name": "acme/shop",
            "title": "Stale PR",
        },
    )
    raw = json.loads(log_path.read_text(encoding="utf-8"))
    raw[0]["at"] = (datetime.now(UTC) - timedelta(hours=30)).isoformat()
    log_path.write_text(json.dumps(raw), encoding="utf-8")

    restarted = WebhookLog(log_path)
    restarted.mark_interrupted()
    ran: list[int] = []
    monkeypatch.setattr(api, "webhook_log", restarted)
    monkeypatch.setattr(api, "RESUME_MAX_AGE_HOURS", 24.0)
    monkeypatch.setattr(
        api, "_audit_pr_background", lambda **kw: ran.append(kw["pr_number"]) or "ok"
    )

    assert api.resume_pending_audits() == []
    assert ran == []
    [delivery] = WebhookLog(log_path).view("github")["deliveries"]
    assert delivery["id"] == old_id
    assert delivery["result"] == "ignored"
    assert delivery["detail"] == "PR #50: não retomado (mais de 24 h)."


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
