# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Adaptador de webhooks do Sentry (Integration Platform) para `ErrorEvent`.

Formato conferido na documentação oficial do Sentry:
- Webhooks (Integration Platform):
  https://docs.sentry.io/organization/integrations/integration-platform/webhooks/
- Error Webhooks (`Sentry-Hook-Resource: error`, `data.error`):
  https://docs.sentry.io/organization/integrations/integration-platform/webhooks/errors/
- Issue Alert Webhooks (`Sentry-Hook-Resource: event_alert`, `data.event`):
  https://docs.sentry.io/organization/integrations/integration-platform/webhooks/issue-alerts/
- Exception & Request Interfaces:
  https://develop.sentry.dev/sdk/data-model/event-payloads/exception/
  https://develop.sentry.dev/sdk/data-model/event-payloads/request/
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from repromend.daemon.ingest.base import MalformedPayloadError
from repromend.daemon.scope.ast_mapper import is_safe_repo_path, normalize_repo_path
from repromend.daemon.storage import is_safe_event_id
from repromend.schemas.events import ErrorEvent, ExceptionInfo, RequestContext, StackFrame
from repromend.sdk.sanitizer import EXTERNAL_PREFIX, build_fingerprint

# Recursos de webhook do Sentry que podem carregar um evento completo com stack trace.
_EVENT_RESOURCES = frozenset({"error", "event_alert"})
# Recursos conhecidos que não trazem exceção com stack trace (ex.: issue, installation).
_IGNORED_DATA_KEYS = frozenset({"issue", "installation", "metric_alert", "comment"})
# SHA git hexadecimal (curto de 7 chars até SHA-1 completo de 40 chars).
_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def verify_sentry_signature(secret: str, raw_body: bytes, signature: str | None) -> bool:
    """Confere `Sentry-Hook-Signature` (HMAC-SHA256 hex do corpo bruto) em tempo constante."""
    if not signature:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature.strip().encode(), expected.encode())


@dataclass(frozen=True)
class _ParsedFrame:
    raw_filename: str
    frame: StackFrame
    in_app: bool | None


def _header_value(headers: Mapping[str, str] | None, name: str) -> str:
    if not headers:
        return ""
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value.strip().lower()
    return ""


def _extract_raw_event(
    payload: dict[str, Any], headers: Mapping[str, str] | None
) -> dict[str, Any] | None:
    data = payload.get("data")
    if not isinstance(data, dict):
        raise MalformedPayloadError("Campo 'data' ausente ou inválido.")

    resource = _header_value(headers, "sentry-hook-resource")
    if resource and resource not in _EVENT_RESOURCES:
        return None

    if resource == "error":
        raw_event = data.get("error")
        if not isinstance(raw_event, dict):
            raise MalformedPayloadError("Objeto 'data.error' ausente ou inválido.")
        return raw_event

    if resource == "event_alert":
        raw_event = data.get("event")
        if not isinstance(raw_event, dict):
            raise MalformedPayloadError("Objeto 'data.event' ausente ou inválido.")
        return raw_event

    # Sem cabeçalho Sentry-Hook-Resource: aceita data.error ou data.event se presentes.
    for key in ("error", "event"):
        if key in data:
            candidate = data[key]
            if not isinstance(candidate, dict):
                raise MalformedPayloadError(f"Objeto 'data.{key}' inválido.")
            return candidate

    if any(key in data for key in _IGNORED_DATA_KEYS):
        return None
    raise MalformedPayloadError("Evento Sentry ausente em 'data'.")


def _parse_timestamp(raw_event: dict[str, Any]) -> datetime:
    raw = raw_event.get("datetime")
    if raw is None:
        raw = raw_event.get("timestamp")
    if raw is None:
        return datetime.now(UTC)
    if isinstance(raw, bool):
        raise MalformedPayloadError("Timestamp do evento inválido.")
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw), tz=UTC)
        except (OverflowError, OSError, ValueError):
            raise MalformedPayloadError("Timestamp do evento inválido.") from None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return datetime.now(UTC)
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            raise MalformedPayloadError("Timestamp do evento inválido.") from None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    raise MalformedPayloadError("Timestamp do evento inválido.")


def _commit_sha_from_release(release: Any) -> str:
    """Usa `release` como `commit_sha` só quando parecer um SHA git; senão cai em `HEAD`."""
    if release is None:
        return "HEAD"
    if not isinstance(release, str):
        raise MalformedPayloadError("Campo 'release' inválido.")
    candidate = release.strip().rsplit("@", 1)[-1].strip()
    # Só dígitos é quase sempre número de build ou data ("20261215"), não um SHA curto.
    if _GIT_SHA_RE.fullmatch(candidate) and (len(candidate) == 40 or not candidate.isdigit()):
        return candidate.lower()
    return "HEAD"


def _format_external_frame(raw_name: str) -> str:
    posix = raw_name.replace("\\", "/")
    parts = [part for part in posix.split("/") if part]
    if "site-packages" in parts:
        tail = parts[len(parts) - parts[::-1].index("site-packages") :]
        if tail:
            return EXTERNAL_PREFIX + "/".join(tail)
    basename = PurePosixPath(posix).name if posix else "unknown"
    return EXTERNAL_PREFIX + (basename or "unknown")


def _parse_frames(raw_frames: list[Any]) -> list[_ParsedFrame]:
    parsed: list[_ParsedFrame] = []
    for item in raw_frames:
        if not isinstance(item, dict):
            raise MalformedPayloadError("Quadro de stack trace inválido.")
        raw_filename = item.get("filename")
        if raw_filename is None:
            raw_filename = item.get("abs_path")
        if raw_filename is not None and not isinstance(raw_filename, str):
            raise MalformedPayloadError("Campo 'filename' do quadro inválido.")
        filename_str = raw_filename or ""

        func = item.get("function")
        if func is not None and not isinstance(func, str):
            raise MalformedPayloadError("Campo 'function' do quadro inválido.")
        func_str = func or "unknown"

        lineno = item.get("lineno")
        if lineno is None:
            lineno_int = 0
        elif isinstance(lineno, bool) or not isinstance(lineno, int):
            raise MalformedPayloadError("Campo 'lineno' do quadro inválido.")
        else:
            lineno_int = lineno

        code_line = item.get("context_line")
        if code_line is not None and not isinstance(code_line, str):
            raise MalformedPayloadError("Campo 'context_line' do quadro inválido.")

        in_app = item.get("in_app")
        if in_app is not None and not isinstance(in_app, bool):
            raise MalformedPayloadError("Campo 'in_app' do quadro inválido.")

        posix_parts = filename_str.replace("\\", "/").split("/")
        if in_app is False or "site-packages" in posix_parts:
            stored_name = _format_external_frame(filename_str)
        elif is_safe_repo_path(filename_str):
            stored_name = normalize_repo_path(filename_str)
        else:
            stored_name = filename_str or "unknown"

        parsed.append(
            _ParsedFrame(
                raw_filename=filename_str,
                frame=StackFrame(
                    filename=stored_name,
                    lineno=lineno_int,
                    function=func_str,
                    code_line=code_line,
                ),
                in_app=in_app,
            )
        )
    return parsed


def _select_culprit(parsed_frames: list[_ParsedFrame]) -> tuple[str, str]:
    """Escolhe o último quadro da aplicação e preserva caminhos inseguros como não-casáveis."""
    explicit_app = [item for item in parsed_frames if item.in_app is True]
    if explicit_app:
        culprit = explicit_app[-1]
    else:
        implicit_app = [
            item
            for item in parsed_frames
            if item.in_app is not False and not item.frame.filename.startswith(EXTERNAL_PREFIX)
        ]
        culprit = implicit_app[-1] if implicit_app else parsed_frames[-1]

    raw = culprit.raw_filename
    if culprit.in_app is False or culprit.frame.filename.startswith(EXTERNAL_PREFIX):
        # Quadro de biblioteca externa nunca pode casar com um agente do repositório.
        culprit_file = "/" + culprit.frame.filename.lstrip("/")
    elif is_safe_repo_path(raw):
        culprit_file = normalize_repo_path(raw)
    else:
        # Caminho absoluto, com ".." ou unidade permanece rejeitado por is_safe_repo_path.
        culprit_file = raw or "/"
    return culprit_file, culprit.frame.function


def _parse_kv_map(raw: Any, field_name: str) -> dict[str, str]:
    """Aceita dict ou lista de pares `[chave, valor]` (ambos usados pela API do Sentry)."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return {str(k): "" if v is None else str(v) for k, v in raw.items()}
    if isinstance(raw, list):
        result: dict[str, str] = {}
        for pair in raw:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise MalformedPayloadError(f"Campo '{field_name}' inválido.")
            key, value = pair
            result[str(key)] = "" if value is None else str(value)
        return result
    raise MalformedPayloadError(f"Campo '{field_name}' inválido.")


def _parse_query_params(raw_query: Any, url_query: str) -> dict[str, str]:
    params: dict[str, str] = {}
    if url_query:
        params.update(dict(parse_qsl(url_query, keep_blank_values=True)))
    if raw_query is None:
        return params
    if isinstance(raw_query, str):
        params.update(dict(parse_qsl(raw_query.lstrip("?"), keep_blank_values=True)))
        return params
    params.update(_parse_kv_map(raw_query, "request.query_string"))
    return params


def _parse_request(raw_event: dict[str, Any]) -> RequestContext | None:
    raw_req = raw_event.get("request")
    if raw_req is None:
        return None
    if not isinstance(raw_req, dict):
        raise MalformedPayloadError("Campo 'request' inválido.")

    method = raw_req.get("method")
    if method is not None and not isinstance(method, str):
        raise MalformedPayloadError("Campo 'request.method' inválido.")

    url = raw_req.get("url")
    if url is not None and not isinstance(url, str):
        raise MalformedPayloadError("Campo 'request.url' inválido.")
    try:
        parts = urlsplit(url) if url else None
    except ValueError:  # "http://[...": a URL está ruim, mas o erro ainda serve
        parts = None
    path = parts.path if parts and parts.path else "/"
    url_query = parts.query if parts else ""

    headers = _parse_kv_map(raw_req.get("headers"), "request.headers")
    query_params = _parse_query_params(raw_req.get("query_string"), url_query)

    body = raw_req.get("data")
    if isinstance(body, str):
        stripped = body.strip()
        if stripped.startswith(("{", "[")):
            try:
                body = json.loads(stripped)
            except (ValueError, RecursionError):
                pass

    return RequestContext(
        method=(method or "GET").upper(),
        path=path,
        query_params=query_params,
        headers=headers,
        body=body,
    )


def _parse_causes(raw_causes: list[dict[str, Any]]) -> list[ExceptionInfo]:
    causes: list[ExceptionInfo] = []
    for item in reversed(raw_causes):
        exc_type = item.get("type")
        if exc_type is not None and not isinstance(exc_type, str):
            raise MalformedPayloadError("Tipo de exceção na cadeia inválido.")
        exc_value = item.get("value")
        if exc_value is not None and not isinstance(exc_value, str):
            raise MalformedPayloadError("Mensagem de exceção na cadeia inválida.")
        exc_module = item.get("module")
        if exc_module is not None and not isinstance(exc_module, str):
            raise MalformedPayloadError("Módulo de exceção na cadeia inválido.")
        causes.append(
            ExceptionInfo(
                type=exc_type or "Exception",
                module=exc_module,
                message=exc_value or "",
            )
        )
    return causes


class SentryAdapter:
    """Converte webhooks de erro/alerta do Sentry em `ErrorEvent`."""

    name = "sentry"

    def parse_event(
        self,
        payload: dict[str, Any],
        headers: Mapping[str, str] | None = None,
    ) -> ErrorEvent | None:
        raw_event = _extract_raw_event(payload, headers)
        if raw_event is None:
            return None

        raw_exc = raw_event.get("exception")
        if raw_exc is None:
            return None
        if not isinstance(raw_exc, dict):
            raise MalformedPayloadError("Campo 'exception' inválido.")

        values = raw_exc.get("values")
        if values is None or values == []:
            return None
        if not isinstance(values, list) or not all(isinstance(v, dict) for v in values):
            raise MalformedPayloadError("Campo 'exception.values' inválido.")

        primary = values[-1]
        stacktrace = primary.get("stacktrace")
        if stacktrace is not None and not isinstance(stacktrace, dict):
            raise MalformedPayloadError("Campo 'stacktrace' inválido.")
        raw_frames = stacktrace.get("frames") if stacktrace else None
        if raw_frames is not None and not isinstance(raw_frames, list):
            raise MalformedPayloadError("Campo 'stacktrace.frames' inválido.")
        if not raw_frames:
            return None

        event_id = raw_event.get("event_id")
        if not isinstance(event_id, str) or not is_safe_event_id(event_id):
            raise MalformedPayloadError("event_id ausente ou inválido.")

        exc_type = primary.get("type")
        if not isinstance(exc_type, str) or not exc_type.strip():
            raise MalformedPayloadError("Tipo da exceção ausente ou inválido.")
        exc_value = primary.get("value")
        if exc_value is not None and not isinstance(exc_value, str):
            raise MalformedPayloadError("Mensagem da exceção inválida.")
        exc_module = primary.get("module")
        if exc_module is not None and not isinstance(exc_module, str):
            raise MalformedPayloadError("Módulo da exceção inválido.")

        environment = raw_event.get("environment")
        if environment is not None and not isinstance(environment, str):
            raise MalformedPayloadError("Campo 'environment' inválido.")

        parsed_frames = _parse_frames(raw_frames)
        culprit_file, culprit_function = _select_culprit(parsed_frames)

        return ErrorEvent(
            event_id=event_id,
            fingerprint=build_fingerprint(exc_type.strip(), culprit_file, culprit_function),
            timestamp=_parse_timestamp(raw_event),
            environment=(environment or "").strip() or "staging",
            commit_sha=_commit_sha_from_release(raw_event.get("release")),
            exception_type=exc_type.strip(),
            exception_message=exc_value or "",
            culprit_file=culprit_file,
            culprit_function=culprit_function,
            frames=[item.frame for item in parsed_frames],
            request=_parse_request(raw_event),
            exception_module=exc_module,
            causes=_parse_causes(values[:-1]),
        )
