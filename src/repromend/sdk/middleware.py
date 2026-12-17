# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import asyncio
import json
import logging
import os
import traceback
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx

from repromend.schemas.events import ErrorEvent, ExceptionInfo, RequestContext, StackFrame
from repromend.sdk.sanitizer import (
    build_fingerprint,
    clean_url,
    is_app_frame,
    normalize_path,
    redact_body,
    redact_secret_patterns,
    redact_value,
    strip_url_secrets,
)

logger = logging.getLogger("repromend.sdk")

ASGIApp = Callable[
    [dict[str, Any], Callable[..., Awaitable[Any]], Callable[..., Awaitable[Any]]],
    Awaitable[None],
]

# 127.0.0.1, não localhost: no Windows, localhost tenta o IPv6 antes e pode estourar o timeout.
DEFAULT_DAEMON_URL = "http://127.0.0.1:8787/events"
SEND_TIMEOUT = 2.0
MAX_CAUSES = 5
MAX_CAUSE_MESSAGE = 1000


def _events_url(url: str) -> str:
    """Completa o endereço do daemon dado sem caminho (`http://127.0.0.1:8787`).

    Sem isso, o daemon recusa todos os eventos e o único sinal é uma linha no log. Um caminho
    próprio (proxy reverso) fica como está.
    """
    parts = urlsplit(url)
    if parts.path in ("", "/") and not parts.query:
        return f"{url.rstrip('/')}/events"
    return url


def _safe_attr(obj: Any, name: str) -> Any:
    try:
        return getattr(obj, name, None)
    except Exception:  # httpx levanta RuntimeError quando `.request` não foi definido
        return None


def exception_info(exc: BaseException) -> ExceptionInfo:
    """Tipo, módulo, mensagem, URL chamada e status HTTP de uma exceção.

    Bibliotecas HTTP guardam a requisição e a resposta na exceção (`exc.request.url`,
    `exc.response.status_code`): é isso que permite à triagem do daemon reconhecer um
    timeout ou um HTTP 429 de um serviço de terceiros.
    """
    request = _safe_attr(exc, "request")
    url = _safe_attr(request, "url") if request is not None else None
    response = _safe_attr(exc, "response")
    status = _safe_attr(response, "status_code") if response is not None else None
    module = type(exc).__module__
    if not isinstance(status, int) and module.startswith("aiohttp"):
        status = _safe_attr(exc, "status")  # aiohttp.ClientResponseError
    return ExceptionInfo(
        type=type(exc).__name__,
        module=module,
        message=redact_secret_patterns(strip_url_secrets(str(exc)))[:MAX_CAUSE_MESSAGE],
        url=clean_url(url) if url is not None else None,
        status_code=status if isinstance(status, int) else None,
    )


def exception_causes(exc: BaseException) -> list[ExceptionInfo]:
    """Cadeia de causas (`raise ... from ...` e erros durante o tratamento de outro)."""
    causes: list[ExceptionInfo] = []
    seen = {id(exc)}
    current: BaseException | None = exc
    while current is not None and len(causes) < MAX_CAUSES:
        nxt = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
        if nxt is None or id(nxt) in seen:
            break
        seen.add(id(nxt))
        causes.append(exception_info(nxt))
        current = nxt
    return causes


class ReproMendMiddleware:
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
        self.app = app
        self.daemon_url = _events_url(
            daemon_url or os.getenv("REPROMEND_DAEMON_URL") or DEFAULT_DAEMON_URL
        )
        self.app_root = Path(app_root or os.getcwd()).resolve()
        self.environment = environment
        self.commit_sha: str = commit_sha or os.getenv("REPROMEND_COMMIT_SHA") or "HEAD"
        self.redact_fields = set(redact_fields or [])
        self.max_body_bytes = max_body_bytes
        self.enabled = (
            enabled
            if enabled is not None
            else os.getenv("REPROMEND_ENABLED", "false").lower() == "true"
        )
        # Mesmo valor de REPROMEND_TOKEN no daemon; sem ele, o daemon só aceita a própria máquina.
        self.token = token or os.getenv("REPROMEND_TOKEN") or None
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
                self._dispatch_async(event)
            except Exception:
                # Defeito no SDK nunca troca a exceção da aplicação nem quebra a resposta.
                logger.warning("ReproMend: não deu para capturar o erro", exc_info=True)
            raise

    def _build_event(self, exc: Exception, scope: dict[str, Any], raw_body: bytes) -> ErrorEvent:
        tb_entries = traceback.extract_tb(exc.__traceback__)
        frames = [
            StackFrame(
                filename=normalize_path(entry.filename, self.app_root),
                lineno=entry.lineno or 0,
                function=entry.name,
                code_line=(
                    redact_secret_patterns(strip_url_secrets(entry.line))
                    if entry.line is not None
                    else None
                ),
            )
            for entry in tb_entries
        ]

        app_frames = [f for f in frames if is_app_frame(f.filename)]
        fallback = StackFrame(filename="unknown", lineno=0, function="unknown")
        culprit = app_frames[-1] if app_frames else (frames[-1] if frames else fallback)

        headers = {
            k.decode("latin-1"): v.decode("latin-1") for k, v in scope.get("headers", [])
        }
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

        exc_type = type(exc).__name__
        info = exception_info(exc)
        return ErrorEvent(
            event_id=uuid.uuid4().hex,
            fingerprint=build_fingerprint(exc_type, culprit.filename, culprit.function),
            environment=self.environment,
            commit_sha=self.commit_sha,
            exception_type=exc_type,
            exception_message=redact_secret_patterns(strip_url_secrets(str(exc))),
            culprit_file=culprit.filename,
            culprit_function=culprit.function,
            frames=frames,
            request=request_ctx,
            exception_module=info.module,
            exception_url=info.url,
            exception_status_code=info.status_code,
            causes=exception_causes(exc),
        )

    def _dispatch_async(self, event: ErrorEvent) -> None:
        task = asyncio.create_task(self._send_event(event))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _send_event(self, event: ErrorEvent) -> None:
        # Falha no daemon jamais pode afetar a aplicação: só registra uma linha, sem o evento.
        try:
            async with httpx.AsyncClient(timeout=SEND_TIMEOUT) as client:
                headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
                response = await client.post(
                    self.daemon_url, json=event.model_dump(mode="json"), headers=headers
                )
        except Exception as exc:
            logger.warning(
                "ReproMend: evento %s não chegou ao daemon em %s: %s",
                event.event_id,
                self.daemon_url,
                type(exc).__name__,
            )
            return
        if response.status_code >= 400:
            logger.warning(
                "ReproMend: daemon em %s recusou o evento %s: HTTP %s",
                self.daemon_url,
                event.event_id,
                response.status_code,
            )
