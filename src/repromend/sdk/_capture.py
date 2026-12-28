# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import asyncio
import logging
import os
import traceback
import uuid
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.parse import urlsplit

from repromend.schemas.events import ErrorEvent, ExceptionInfo, RequestContext, StackFrame
from repromend.sdk.sanitizer import (
    build_fingerprint,
    clean_url,
    is_app_frame,
    normalize_path,
    redact_secret_patterns,
    strip_url_secrets,
)

logger = logging.getLogger("repromend.sdk")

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


def enabled_from_env() -> bool:
    return os.getenv("REPROMEND_ENABLED", "false").lower() == "true"


class EventReporter:
    def __init__(
        self,
        daemon_url: str | None = None,
        app_root: str | Path | None = None,
        environment: str = "staging",
        commit_sha: str | None = None,
        token: str | None = None,
    ) -> None:
        self.daemon_url = _events_url(
            daemon_url or os.getenv("REPROMEND_DAEMON_URL") or DEFAULT_DAEMON_URL
        )
        self.app_root = Path(app_root or os.getcwd()).resolve()
        self.environment = environment
        self.commit_sha: str = commit_sha or os.getenv("REPROMEND_COMMIT_SHA") or "HEAD"
        self.token = token or os.getenv("REPROMEND_TOKEN") or None

    def build_event(self, exc: BaseException, request: RequestContext | None = None) -> ErrorEvent:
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
            request=request,
            exception_module=info.module,
            exception_url=info.url,
            exception_status_code=info.status_code,
            causes=exception_causes(exc),
        )

    def _dispatch_async(self, event: ErrorEvent, tasks: set[asyncio.Task[None]]) -> None:
        coro = self._send_event(event)
        try:
            task = asyncio.create_task(coro)
        except Exception:
            coro.close()
            raise
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def _log_send_failure(self, event: ErrorEvent, exc: Exception) -> None:
        logger.warning(
            "ReproMend: evento %s não chegou ao daemon %s: %s",
            event.event_id,
            clean_url(self.daemon_url) or "?",
            type(exc).__name__,
        )

    def _check_status(self, event: ErrorEvent, status: int) -> None:
        if status >= 400:
            logger.warning(
                "ReproMend: daemon %s recusou o evento %s: HTTP %s",
                clean_url(self.daemon_url) or "?",
                event.event_id,
                status,
            )

    async def _send_event(self, event: ErrorEvent) -> None:
        try:
            # httpx é opcional; importar o sanitizador não exige o extra [sdk].
            import httpx

            async with httpx.AsyncClient(timeout=SEND_TIMEOUT) as client:
                response = await client.post(
                    self.daemon_url, json=event.model_dump(mode="json"), headers=self._headers()
                )
        except Exception as exc:
            self._log_send_failure(event, exc)
        else:
            self._check_status(event, response.status_code)

    def _send_event_sync(self, event: ErrorEvent) -> None:
        try:
            import httpx

            with httpx.Client(timeout=SEND_TIMEOUT) as client:
                response = client.post(
                    self.daemon_url, json=event.model_dump(mode="json"), headers=self._headers()
                )
        except Exception as exc:
            self._log_send_failure(event, exc)
        else:
            self._check_status(event, response.status_code)


def capture_exception(exc: BaseException) -> None:
    """Reporta um erro sem criar nem alterar o loop de eventos da aplicação."""
    try:
        if not enabled_from_env():
            return
        reporter = EventReporter()
        event = reporter.build_event(exc)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            reporter._send_event_sync(event)
        else:
            # Sobrevive ao encerramento do loop sem bloquear a aplicação.
            Thread(target=reporter._send_event_sync, args=(event,), daemon=False).start()
    except Exception as failure:
        logger.warning("ReproMend: não deu para capturar o erro: %s", type(failure).__name__)
