# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import asyncio
import logging
from typing import Any

import httpx
import pytest

from repromend.schemas.events import ErrorEvent
from repromend.sdk.middleware import ReproMendMiddleware


async def _app(scope: Any, receive: Any, send: Any) -> None:
    return None


def _event() -> ErrorEvent:
    middleware = ReproMendMiddleware(_app, enabled=True)
    try:
        raise RuntimeError("segredo-do-corpo")
    except RuntimeError as exc:
        scope = {"type": "http", "method": "POST", "path": "/x", "headers": []}
        return middleware._build_event(exc, scope, b'{"senha": "segredo-do-corpo"}')


def _use_transport(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw))


@pytest.mark.parametrize(
    ("given", "used"),
    [
        ("http://127.0.0.1:8787", "http://127.0.0.1:8787/events"),
        ("http://127.0.0.1:8787/", "http://127.0.0.1:8787/events"),
        ("http://127.0.0.1:8787/events", "http://127.0.0.1:8787/events"),
        (
            "https://proxy.exemplo.test/repromend/events",
            "https://proxy.exemplo.test/repromend/events",
        ),
    ],
)
def test_daemon_url_without_the_path_is_completed(given: str, used: str) -> None:
    assert ReproMendMiddleware(_app, daemon_url=given).daemon_url == used


def test_default_daemon_url_is_ipv4_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REPROMEND_DAEMON_URL", raising=False)
    assert ReproMendMiddleware(_app).daemon_url == "http://127.0.0.1:8787/events"

    monkeypatch.setenv("REPROMEND_DAEMON_URL", "http://outro:9000/events")
    assert ReproMendMiddleware(_app).daemon_url == "http://outro:9000/events"


def test_send_failure_is_logged_in_one_line_without_the_event(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("conexão recusada", request=request)

    _use_transport(monkeypatch, refuse)
    event = _event()
    middleware = ReproMendMiddleware(
        _app, daemon_url="http://alice:private@127.0.0.1:9/events?token=hidden#fragment"
    )

    with caplog.at_level(logging.WARNING, logger="repromend.sdk"):
        asyncio.run(middleware._send_event(event))  # não levanta

    [record] = [r for r in caplog.records if r.name == "repromend.sdk"]
    message = record.getMessage()
    assert record.levelno == logging.WARNING
    assert event.event_id in message and "ConnectError" in message
    assert "\n" not in message and record.exc_info is None
    assert "http://127.0.0.1:9" in message
    assert all(
        s not in message for s in ("alice", "private", "hidden", "fragment", "segredo-do-corpo")
    )


def test_daemon_rejection_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _use_transport(monkeypatch, lambda request: httpx.Response(401))
    middleware = ReproMendMiddleware(_app, daemon_url="http://alice:private@d/events?token=hidden")

    with caplog.at_level(logging.WARNING, logger="repromend.sdk"):
        asyncio.run(middleware._send_event(_event()))

    assert "HTTP 401" in caplog.text and "http://d" in caplog.text
    assert all(s not in caplog.text for s in ("alice", "private", "hidden"))


def test_successful_send_logs_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _use_transport(monkeypatch, lambda request: httpx.Response(202))
    middleware = ReproMendMiddleware(_app, daemon_url="http://d/events")

    with caplog.at_level(logging.WARNING, logger="repromend.sdk"):
        asyncio.run(middleware._send_event(_event()))

    assert not [r for r in caplog.records if r.name == "repromend.sdk"]


def test_send_failure_never_changes_the_app_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("conexão recusada", request=request)

    _use_transport(monkeypatch, refuse)

    async def failing_app(scope: Any, receive: Any, send: Any) -> None:
        raise ValueError("erro da aplicação")

    middleware = ReproMendMiddleware(failing_app, daemon_url="http://d/events", enabled=True)

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    async def run() -> None:
        scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
        with pytest.raises(ValueError, match="erro da aplicação"):
            await middleware(scope, receive, None)
        await asyncio.gather(*middleware._background_tasks)

    with caplog.at_level(logging.WARNING, logger="repromend.sdk"):
        asyncio.run(run())

    assert any("não chegou ao daemon" in r.getMessage() for r in caplog.records)
