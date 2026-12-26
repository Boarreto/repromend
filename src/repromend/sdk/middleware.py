# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from repromend.schemas.events import ErrorEvent, RequestContext
from repromend.sdk._capture import DEFAULT_DAEMON_URL as DEFAULT_DAEMON_URL
from repromend.sdk._capture import MAX_CAUSE_MESSAGE as MAX_CAUSE_MESSAGE
from repromend.sdk._capture import MAX_CAUSES as MAX_CAUSES
from repromend.sdk._capture import SEND_TIMEOUT as SEND_TIMEOUT
from repromend.sdk._capture import EventReporter, enabled_from_env
from repromend.sdk._capture import exception_causes as exception_causes
from repromend.sdk._capture import exception_info as exception_info
from repromend.sdk.sanitizer import redact_body, redact_value

logger = logging.getLogger("repromend.sdk")

ASGIApp = Callable[
    [dict[str, Any], Callable[..., Awaitable[Any]], Callable[..., Awaitable[Any]]],
    Awaitable[None],
]


class ReproMendMiddleware(EventReporter):
    def __init__(
        self,
        app: ASGIApp,
        daemon_url: str | None = None,
        app_root: str | Path | None = None,
        environment: str = "staging",
        commit_sha: str | None = None,
        redact_fields: list[str] | None = None,
        max_body_bytes: int = 16_384,
        enabled: bool | None = None,
        token: str | None = None,
    ) -> None:
        super().__init__(daemon_url, app_root, environment, commit_sha, token)
        self.app = app
        self.redact_fields = set(redact_fields or [])
        self.max_body_bytes = max_body_bytes
        self.enabled = enabled if enabled is not None else enabled_from_env()
        self._background_tasks: set[asyncio.Task[None]] = set()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if not self.enabled or scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        cached_body = bytearray()

        async def receive_with_capture() -> dict[str, Any]:
            message = await receive()
            if message["type"] == "http.request" and len(cached_body) < self.max_body_bytes:
                chunk = message.get("body", b"")
                remaining = self.max_body_bytes - len(cached_body)
                cached_body.extend(chunk[:remaining])
            return message

        try:
            await self.app(scope, receive_with_capture, send)
        except Exception as exc:
            try:
                event = self._build_event(exc, scope, bytes(cached_body))
                self._dispatch_async(event, self._background_tasks)
            except Exception as failure:
                # Defeito no SDK nunca troca a exceção da aplicação nem quebra a resposta.
                logger.warning(
                    "ReproMend: não deu para capturar o erro: %s", type(failure).__name__
                )
            raise

    def _build_event(self, exc: Exception, scope: dict[str, Any], raw_body: bytes) -> ErrorEvent:
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope.get("headers", [])}
        query_params = dict(parse_qsl(scope.get("query_string", b"").decode("latin-1")))

        parsed_body: Any = None
        if raw_body:
            try:
                parsed_body = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                parsed_body = raw_body.decode("utf-8", errors="replace")

        request_ctx = RequestContext(
            method=scope.get("method", "UNKNOWN"),
            path=scope.get("path", "/"),
            query_params=redact_value(query_params, self.redact_fields),
            headers=redact_value(headers, self.redact_fields),
            body=redact_body(parsed_body, self.redact_fields),
        )

        return self.build_event(exc, request_ctx)
