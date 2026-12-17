# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""Alertas por webhook: um aviso por incidente, com o desfecho e o que fazer.

O daemon faz um POST com JSON para `REPROMEND_ALERT_WEBHOOK_URL` (n8n, Make, Zapier ou um
sistema seu, que podem repassar para WhatsApp, Telegram, e-mail...). Com
`REPROMEND_ALERT_TOKEN`, o pedido leva `Authorization: Bearer <token>` para o receptor
conferir a origem. O campo `text` já vem pronto para ser enviado como mensagem.

O alerta sai da sua infraestrutura (e muitas vezes vai parar num chat), então a mensagem
do erro, o caminho da requisição e a causa escrita pelo modelo passam por
`mask_personal_data` (e-mail, CPF, CNPJ, cartão, telefone, IP). `REPROMEND_ALERT_DETAIL`:
`masked` (padrão), `minimal` (sem mensagem nem causa, só tipo e local) ou `full`.

Falha no envio nunca derruba o ciclo: vira um passo "alert" na linha do tempo.
"""

import os
from collections.abc import Callable
from typing import Any, Literal

import httpx

from repromend.daemon.orchestrator.loop import HealingOutcome
from repromend.schemas.events import ErrorEvent, ExternalDiagnosis
from repromend.sdk.sanitizer import (
    mask_personal_data,
    redact_secret_patterns,
    strip_url_secrets,
)

ALERT_URL_ENV = "REPROMEND_ALERT_WEBHOOK_URL"
ALERT_TOKEN_ENV = "REPROMEND_ALERT_TOKEN"
PUBLIC_URL_ENV = "REPROMEND_PUBLIC_URL"
ALERT_DETAIL_ENV = "REPROMEND_ALERT_DETAIL"

# De onde vêm os valores: o ambiente, ou as configurações do painel quando o daemon chama
# `use_lookup` (ver repromend.daemon.settings).
_lookup: Callable[[str], str | None] = os.getenv


def use_lookup(lookup: Callable[[str], str | None]) -> None:
    global _lookup
    _lookup = lookup


ALERT_TIMEOUT_SECONDS = 5.0
MAX_MESSAGE_CHARS = 500

AlertKind = Literal["external", "fixed", "not_fixed", "error"]
AlertDetail = Literal["masked", "minimal", "full"]

NOT_FIXED_REASONS = {
    "repro_failed": (
        "O agente não conseguiu reproduzir o erro num teste, então nada foi alterado."
    ),
    "max_iterations_exceeded": "A correção não passou na sandbox no limite de tentativas.",
    "guardrail_blocked": (
        "A correção proposta saía do escopo do módulo e foi bloqueada pelos guardrails."
    ),
}


def webhook_url() -> str | None:
    url = (_lookup(ALERT_URL_ENV) or "").strip()
    return url if url.startswith(("http://", "https://")) else None


def alert_detail() -> AlertDetail:
    value = (_lookup(ALERT_DETAIL_ENV) or "masked").strip().lower()
    return value if value in ("minimal", "full") else "masked"  # type: ignore[return-value]


def _outgoing(text: str | None, detail: AlertDetail) -> str | None:
    """Texto que sai no alerta: sem segredo de URL e, salvo `full`, sem dado pessoal."""
    if text is None or detail == "minimal":
        return None
    text = redact_secret_patterns(strip_url_secrets(text))
    return text if detail == "full" else mask_personal_data(text)


def panel_link(event_id: str) -> str | None:
    base = (_lookup(PUBLIC_URL_ENV) or "").strip().rstrip("/")
    return f"{base}/ui?incident={event_id}" if base else None


def build_alert(
    event: ErrorEvent,
    kind: AlertKind,
    *,
    agent_name: str | None = None,
    diagnosis: ExternalDiagnosis | None = None,
    outcome: HealingOutcome | None = None,
    pr_url: str | None = None,
    error: str | None = None,
    detail: AlertDetail | None = None,
) -> dict[str, Any]:
    detail = detail or alert_detail()
    message = _outgoing(event.exception_message[:MAX_MESSAGE_CHARS], detail)
    where = f"{event.culprit_file}:{event.culprit_function}"
    request = None
    if event.request is not None:
        path = _outgoing(event.request.path, "masked" if detail == "minimal" else detail)
        request = f"{event.request.method} {path}"
    error_line = f"{event.exception_type}: {message}" if message else event.exception_type
    root_cause = _outgoing(outcome.root_cause, detail) if outcome is not None else None
    error = _outgoing(error, "masked" if detail == "minimal" else detail)
    action: str | None = None

    if kind == "external" and diagnosis is not None:
        severity = "warning"
        title = f"Problema externo: {diagnosis.service}"
        lines = [
            f"⚠️ {title} (não é bug no código)",
            diagnosis.diagnosis,
            f"O que fazer: {diagnosis.action}",
        ]
        action = diagnosis.action
    elif kind == "fixed":
        severity = "info"
        title = f"Correção pronta: {event.exception_type} em {event.culprit_function}"
        lines = [f"✅ {title}"]
        if root_cause:
            lines.append(f"Causa: {root_cause}")
        if pr_url:
            lines.append(f"Pull Request para revisão: {pr_url}")
            action = "Revisar e aprovar o Pull Request."
        else:
            lines.append("Rascunho do PR salvo no daemon (modo rascunho).")
            action = "Revisar o rascunho do PR no painel."
    elif kind == "not_fixed":
        severity = "warning"
        status = outcome.status if outcome is not None else "?"
        title = f"Sem correção automática: {event.exception_type} em {event.culprit_function}"
        reason = NOT_FIXED_REASONS.get(status, f"O ciclo terminou com status {status}.")
        lines = [f"🟠 {title}", reason]
        action = "Ver o incidente no painel e corrigir manualmente."
    else:
        severity = "error"
        title = f"Erro no ciclo do ReproMend: {event.exception_type}"
        lines = [f"🔴 {title}", f"Falha: {error}" if error else "O ciclo falhou."]
        action = "Ver o log do daemon e o incidente no painel."

    lines.append(f"Erro: {error_line}")
    lines.append(f"Onde: {where}" + (f" · {request}" if request else ""))
    if agent_name:
        lines.append(f"Agente: {agent_name}")
    link = panel_link(event.event_id)
    if link:
        lines.append(f"Painel: {link}")

    return {
        "source": "repromend",
        "kind": kind,
        "severity": severity,
        "title": title,
        "text": "\n".join(lines),
        "action": action,
        "agent": agent_name,
        "incident": {
            "event_id": event.event_id,
            "timestamp": event.timestamp.isoformat(),
            "environment": event.environment,
            "commit_sha": event.commit_sha,
            "exception_type": event.exception_type,
            "exception_message": message,
            "culprit": where,
            "request": request,
        },
        "external": diagnosis.model_dump(mode="json") if diagnosis is not None else None,
        "outcome": (
            {
                "status": outcome.status,
                "iterations": outcome.iterations_used,
                "root_cause": root_cause,
            }
            if outcome is not None
            else None
        ),
        "pr_url": pr_url,
        "panel_url": link,
    }


def send_alert(payload: dict[str, Any], url: str, token: str | None = None) -> tuple[bool, str]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        response = httpx.post(url, json=payload, headers=headers, timeout=ALERT_TIMEOUT_SECONDS)
    except httpx.HTTPError as exc:
        return False, f"falha ao enviar: {type(exc).__name__}"
    if response.is_success:
        return True, f"enviado (HTTP {response.status_code})"
    return False, f"o webhook respondeu HTTP {response.status_code}"


def notify(payload: dict[str, Any], progress: Any) -> None:
    """Envia o alerta se houver webhook configurado e registra o resultado na linha do tempo."""
    url = webhook_url()
    if url is None:
        return
    ok, detail = send_alert(payload, url, _lookup(ALERT_TOKEN_ENV) or None)
    progress("alert", {"sent": ok, "kind": payload["kind"], "message": detail})


def sample_alert() -> dict[str, Any]:
    """Alerta de exemplo (serviço externo fictício), para conferir o receptor."""
    event = ErrorEvent(
        event_id="alerttest",
        fingerprint="alerttest",
        environment="teste",
        exception_type="ReadTimeout",
        exception_message="The read operation timed out",
        culprit_file="app/clientes/sync.py",
        culprit_function="sincronizar_clientes",
        frames=[],
    )
    diagnosis = ExternalDiagnosis(
        service="API de exemplo",
        category="timeout",
        diagnosis="A chamada ao serviço api.exemplo.com passou do tempo limite.",
        action="Este é um alerta de teste do ReproMend: nada a fazer.",
        host="api.exemplo.com",
        rule="alert-test",
    )
    return build_alert(event, "external", diagnosis=diagnosis)


def alert_token() -> str | None:
    return _lookup(ALERT_TOKEN_ENV) or None
