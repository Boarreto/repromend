# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from repromend.schemas.events import ErrorEvent
from repromend.sdk import capture_exception


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    real_client = httpx.AsyncClient
    monkeypatch.setenv("REPROMEND_ENABLED", "True")
    monkeypatch.setenv("REPROMEND_DAEMON_URL", "https://daemon.example.test")
    monkeypatch.setenv("REPROMEND_COMMIT_SHA", "release-42")
    monkeypatch.setenv("REPROMEND_TOKEN", "sdk-test-value")

    def install(handler: Callable[[httpx.Request], httpx.Response]) -> None:
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
        )

    return install


def test_capture_from_a_script(transport: Callable[..., None]) -> None:
    sent: list[httpx.Request] = []

    def accept(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(202)

    transport(accept)
    try:
        try:
            raise ValueError("https://source.example.test/data?q=test-only")
        except ValueError as cause:
            raise RuntimeError("could not load record") from cause
    except RuntimeError as original:
        capture_exception(original)

    [request] = sent
    assert request.method == "POST" and str(request.url) == "https://daemon.example.test/events"
    assert request.headers["Authorization"] == "Bearer sdk-test-value"
    event = ErrorEvent.model_validate_json(request.content)
    assert event.request is None
    assert event.commit_sha == "release-42" and event.environment == "staging"
    assert event.exception_message == "could not load record"
    assert event.culprit_function == "test_capture_from_a_script"
    assert not Path(event.culprit_file).is_absolute()
    assert event.frames and event.fingerprint
    assert event.causes[0].message == "https://source.example.test/data"
    assert "test-only" not in json.dumps(event.model_dump(mode="json"))


def test_capture_in_a_running_loop(transport: Callable[..., None]) -> None:
    async def run() -> None:
        sent = asyncio.Event()
        events: list[ErrorEvent] = []

        def accept(request: httpx.Request) -> httpx.Response:
            events.append(ErrorEvent.model_validate_json(request.content))
            sent.set()
            return httpx.Response(202)

        transport(accept)
        capture_exception(LookupError("record missing"))
        await asyncio.wait_for(sent.wait(), timeout=2)
        [event] = events
        assert event.request is None and event.exception_type == "LookupError"

    asyncio.run(run())


@pytest.mark.parametrize("in_loop", [False, True])
def test_daemon_down_preserves_original(
    in_loop: bool, transport: Callable[..., None], caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("synthetic outage", request=request)

    transport(refuse)
    original = LookupError("synthetic record")

    def handle() -> None:
        try:
            raise original
        except LookupError as exc:
            capture_exception(exc)
            raise

    async def run() -> None:
        try:
            handle()
        finally:
            await asyncio.sleep(0)  # Let the queued send reach the in-memory transport.

    with (
        caplog.at_level(logging.WARNING, logger="repromend.sdk"),
        pytest.raises(LookupError) as err,
    ):
        asyncio.run(run()) if in_loop else handle()
    assert err.value is original
    assert "ConnectError" in caplog.text and "synthetic record" not in caplog.text


@pytest.mark.parametrize("setting", [None, "false"])
def test_disabled_skips_capture(
    setting: str | None, monkeypatch: pytest.MonkeyPatch, transport: Callable[..., None]
) -> None:
    if setting is None:
        monkeypatch.delenv("REPROMEND_ENABLED")
    else:
        monkeypatch.setenv("REPROMEND_ENABLED", setting)
    transport(lambda _request: pytest.fail("disabled SDK attempted delivery"))

    class UnformattedError(Exception):
        def __str__(self) -> str:
            pytest.fail("disabled SDK inspected the exception")

    capture_exception(UnformattedError())


def test_sdk_build_failure_isolated(
    transport: Callable[..., None], caplog: pytest.LogCaptureFixture
) -> None:
    transport(lambda _request: pytest.fail("malformed event reached transport"))

    class UnformattableError(Exception):
        def __str__(self) -> str:
            raise ValueError("not for logs")

    original = UnformattableError()
    with pytest.raises(UnformattableError) as err:
        try:
            raise original
        except UnformattableError as exc:
            capture_exception(exc)
            raise
    assert err.value is original
    assert "not for logs" not in caplog.text
