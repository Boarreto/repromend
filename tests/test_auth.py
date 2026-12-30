# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from repromend.daemon import api, cli
from repromend.daemon.auth import is_loopback_host, token_problem
from repromend.daemon.storage import EventStore
from repromend.schemas.events import ErrorEvent
from repromend.sdk.middleware import ReproMendMiddleware

TOKEN = "s3cret-token-for-tests-0123456789"
PROTECTED = [
    "/api/info",
    "/api/incidents",
    "/api/incidents/nope",
    "/api/agents",
    "/api/proactive",
    "/api/proactive/nope",
    "/api/cooldowns",
    "/api/security",
    "/api/incidents/nope/patch",
    "/incidents",
    "/metrics",
]


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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


def _client(host: str, base_url: str = "http://127.0.0.1:8787") -> TestClient:
    return TestClient(api.app, base_url=base_url, client=(host, 50000))


def _event_payload() -> dict[str, Any]:
    event = ErrorEvent(
        event_id="evt-auth",
        fingerprint="fp",
        environment="test",
        commit_sha="HEAD",
        exception_type="ZeroDivisionError",
        exception_message="x",
        culprit_file="app/outside/scope.py",
        culprit_function="f",
        frames=[],
    )
    return event.model_dump(mode="json")


def test_without_token_only_loopback_is_served() -> None:
    local, remote = _client("127.0.0.1"), _client("192.168.0.20")
    for path in PROTECTED:
        assert local.get(path).status_code in (200, 404), path
        assert remote.get(path).status_code == 403, path
    assert remote.post("/events", json=_event_payload()).status_code == 403
    assert local.post("/events", json=_event_payload()).status_code == 202


@pytest.mark.parametrize("base_url", ["http://localhost:8787", "http://[::1]:8787"])
def test_without_token_loopback_host_names_are_served(base_url: str) -> None:
    assert _client("127.0.0.1", base_url).get("/api/info").status_code == 200


def test_without_token_foreign_host_header_is_refused() -> None:
    # Uma página de outro domínio que passa a resolver para 127.0.0.1 (DNS rebinding).
    rebinding = _client("127.0.0.1", "http://evil.example:8787")
    assert rebinding.get("/api/info").status_code == 403
    assert rebinding.post("/events", json=_event_payload()).status_code == 403


def test_token_is_required_from_everyone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REPROMEND_TOKEN", TOKEN)
    for host in ("127.0.0.1", "10.0.0.5"):
        client = _client(host)
        for path in PROTECTED:
            assert client.get(path).status_code == 401, (host, path)
            wrong = client.get(path, headers={"Authorization": "Bearer wrong"})
            assert wrong.status_code == 401
            ok = client.get(path, headers={"Authorization": f"Bearer {TOKEN}"})
            assert ok.status_code in (200, 404)
        assert client.post("/events", json=_event_payload()).status_code == 401
        sent = client.post(
            "/events", json=_event_payload(), headers={"Authorization": f"Bearer {TOKEN}"}
        )
        assert sent.status_code == 202


def test_public_routes_stay_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REPROMEND_TOKEN", TOKEN)
    client = _client("10.0.0.5")
    assert client.get("/health").status_code == 200
    assert client.get("/ui").status_code == 200  # a página não tem dados; ela pede o token


def test_loopback_and_token_rules() -> None:
    assert is_loopback_host("127.0.0.1") and is_loopback_host("::1")
    assert is_loopback_host("localhost") and is_loopback_host("[::1]")
    assert not is_loopback_host("0.0.0.0") and not is_loopback_host("testclient")
    assert not is_loopback_host(None)
    assert token_problem(None) is None and token_problem(TOKEN) is None
    assert token_problem("curto") is not None


def test_serve_refuses_network_bind_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda *a, **k: started.append(k))
    runner = CliRunner()

    refused = runner.invoke(cli.app, ["serve", "--host", "0.0.0.0"])
    assert refused.exit_code == 2 and not started

    assert runner.invoke(cli.app, ["serve"]).exit_code == 0
    assert started[-1]["host"] == "127.0.0.1"

    monkeypatch.setenv("REPROMEND_TOKEN", "curto")
    assert runner.invoke(cli.app, ["serve"]).exit_code == 2

    monkeypatch.setenv("REPROMEND_TOKEN", TOKEN)
    assert runner.invoke(cli.app, ["serve", "--host", "0.0.0.0"]).exit_code == 0
    assert started[-1]["host"] == "0.0.0.0"


def test_sdk_sends_bearer_token(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []
    transport = httpx.MockTransport(lambda req: seen.append(req) or httpx.Response(202))
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw))

    async def app(scope: Any, receive: Any, send: Any) -> None:
        return None

    event = ErrorEvent.model_validate(_event_payload())
    with_token = ReproMendMiddleware(app, daemon_url="http://d/events", token=TOKEN)
    asyncio.run(with_token._send_event(event))
    assert seen[-1].headers["authorization"] == f"Bearer {TOKEN}"

    without = ReproMendMiddleware(app, daemon_url="http://d/events")
    asyncio.run(without._send_event(event))
    assert "authorization" not in seen[-1].headers
