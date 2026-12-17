# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Checagens determinísticas de postura de segurança do daemon (sem rede, sem segredos)."""

import os
from pathlib import Path
from typing import Any, Literal

from repromend.daemon import alerts
from repromend.daemon.auth import configured_token, token_problem
from repromend.daemon.preflight import SCOPE_ERRORS
from repromend.daemon.settings import SettingsStore
from repromend.daemon.state_dir import state_problem
from repromend.schemas.config import ScopeFileConfig, load_scope_config

CheckStatus = Literal["ok", "warn", "bad"]

_SENSITIVE_OWNER_PATTERNS = ("auth", "security", ".git", ".env", "secret", "credential")


def _check(
    check_id: str,
    title: str,
    status: CheckStatus,
    detail: str,
    action: str | None = None,
) -> dict[str, Any]:
    return {
        "id": check_id,
        "title": title,
        "status": status,
        "detail": detail,
        "action": action,
    }


def _check_auth(settings: SettingsStore) -> dict[str, Any]:
    token = configured_token()
    problem = token_problem(token)
    if problem:
        return _check(
            "daemon_auth",
            "Autenticação da API",
            "bad",
            problem,
            "Defina REPROMEND_TOKEN com pelo menos 16 caracteres aleatórios.",
        )
    public_url = (settings.get("public_url") or "").strip()
    if token:
        return _check(
            "daemon_auth",
            "Autenticação da API",
            "ok",
            "REPROMEND_TOKEN ativo (Bearer em tempo constante) + anti-CSRF nas ações do painel.",
        )
    if public_url and not any(
        host in public_url for host in ("127.0.0.1", "localhost", "[::1]")
    ):
        return _check(
            "daemon_auth",
            "Autenticação da API",
            "warn",
            "Endereço público configurado sem REPROMEND_TOKEN.",
            "Defina REPROMEND_TOKEN antes de aceitar tráfego vindo de proxy ou outro host.",
        )
    return _check(
        "daemon_auth",
        "Autenticação da API",
        "ok",
        "Restrito a loopback (127.0.0.1) com proteção contra DNS rebinding e anti-CSRF.",
    )


def _check_state_dir(state_dir: Path, settings_path: Path) -> dict[str, Any]:
    git_issue = state_problem(state_dir)
    if git_issue is not None:
        return _check(
            "state_protection",
            "Proteção da pasta de estado",
            "bad",
            git_issue["message"],
            git_issue["action"],
        )
    if os.name == "posix" and settings_path.is_file():
        mode = settings_path.stat().st_mode & 0o777
        if mode & 0o077:
            return _check(
                "state_protection",
                "Proteção da pasta de estado",
                "warn",
                f"settings.json legível por outros usuários (permissão {oct(mode)}).",
                f"Rode chmod 600 {settings_path} para restringir o arquivo de chaves.",
            )
    if os.name == "nt" and settings_path.is_file():
        return _check(
            "state_protection",
            "Proteção da pasta de estado",
            "ok",
            "Pasta .repromend fora do Git; ACL NTFS restrita aplicada ao salvar settings.json.",
        )
    return _check(
        "state_protection",
        "Proteção da pasta de estado",
        "ok",
        "Pasta .repromend fora do Git e chaves mascaradas na API.",
    )


def _check_scope_security(config: ScopeFileConfig | None) -> list[dict[str, Any]]:
    if config is None:
        return [
            _check(
                "sandbox_network",
                "Isolamento de rede da sandbox",
                "warn",
                "agent-scope.yaml indisponível ou inválido; não foi possível auditar.",
                "Rode repromend validate-config na raiz da aplicação.",
            )
        ]

    checks: list[dict[str, Any]] = []
    if config.sandbox.network_access:
        checks.append(
            _check(
                "sandbox_network",
                "Isolamento de rede da sandbox",
                "warn",
                "sandbox.network_access está ligado: código gerado pelo LLM pode acessar a rede.",
                "Defina network_access: false e inclua dependências na imagem da sandbox.",
            )
        )
    else:
        checks.append(
            _check(
                "sandbox_network",
                "Isolamento de rede da sandbox",
                "ok",
                "Rede interna (internal=True), cap_drop=ALL e no-new-privileges ativos.",
            )
        )

    auto_merge_agents = [a.name for a in config.agents if a.guardrails.auto_merge]
    no_repro_agents = [a.name for a in config.agents if not a.guardrails.require_repro_test]
    if auto_merge_agents:
        checks.append(
            _check(
                "human_review",
                "Revisão humana obrigatória",
                "bad",
                f"auto_merge ligado em: {', '.join(auto_merge_agents)}.",
                "Mantenha auto_merge: false para revisão humana de cada PR.",
            )
        )
    elif no_repro_agents:
        checks.append(
            _check(
                "human_review",
                "Revisão humana & prova RED",
                "warn",
                f"require_repro_test desligado em: {', '.join(no_repro_agents)}.",
                "Ative require_repro_test: true para exigir reprodução RED antes do patch.",
            )
        )
    else:
        checks.append(
            _check(
                "human_review",
                "Revisão humana & prova RED",
                "ok",
                "auto_merge: false e prova RED obrigatória em todos os agentes.",
            )
        )

    broad_agents: list[str] = []
    sensitive_agents: list[str] = []
    for agent in config.agents:
        for pattern in agent.owner_paths:
            clean = pattern.strip().lstrip("./")
            if clean in ("*", "**", "**/*", "*.py", "**/*.py"):
                broad_agents.append(f"{agent.name} ({pattern})")
            elif any(word in clean.lower() for word in _SENSITIVE_OWNER_PATTERNS):
                sensitive_agents.append(f"{agent.name} ({pattern})")
    if broad_agents or sensitive_agents:
        details = []
        if broad_agents:
            details.append(f"escopo amplo demais: {', '.join(broad_agents)}")
        if sensitive_agents:
            details.append(f"caminhos sensíveis: {', '.join(sensitive_agents)}")
        checks.append(
            _check(
                "scope_boundaries",
                "Fronteiras de escopo (owner_paths)",
                "warn",
                "; ".join(details) + ".",
                "Restrinja owner_paths a módulos específicos e evite auth/segredos.",
            )
        )
    else:
        checks.append(
            _check(
                "scope_boundaries",
                "Fronteiras de escopo (owner_paths)",
                "ok",
                f"{len(config.agents)} agente(s) com escopo estreito e sem caminhos sensíveis.",
            )
        )
    return checks


def _check_webhooks_and_alerts() -> list[dict[str, Any]]:
    gh_secret = bool((os.getenv("REPROMEND_GITHUB_WEBHOOK_SECRET") or "").strip())
    sentry_secret = bool((os.getenv("REPROMEND_SENTRY_WEBHOOK_SECRET") or "").strip())
    enabled_hooks = [
        name
        for name, on in (("/webhooks/github", gh_secret), ("/ingest/sentry", sentry_secret))
        if on
    ]
    hook_detail = (
        f"HMAC-SHA256 ativo em {', '.join(enabled_hooks)}."
        if enabled_hooks
        else "Webhooks externos desligados (retornam 404 até configurar segredo HMAC)."
    )
    checks = [_check("webhooks_hmac", "Webhooks externos (HMAC)", "ok", hook_detail)]

    detail_mode = alerts.alert_detail()
    has_webhook = alerts.webhook_url() is not None
    if has_webhook and detail_mode == "full":
        checks.append(
            _check(
                "alert_pii",
                "Mascaramento de PII em alertas",
                "warn",
                "REPROMEND_ALERT_DETAIL=full envia mensagens sem mascaramento de PII.",
                "Use masked (padrão) ou minimal para proteger e-mail, CPF, CNPJ e telefone.",
            )
        )
    else:
        checks.append(
            _check(
                "alert_pii",
                "Mascaramento de PII em alertas",
                "ok",
                f"Modo de detalhe '{detail_mode}' ativo (dados pessoais mascarados por padrão).",
            )
        )
    return checks


def run_security_checks(
    scope_file: Path,
    state_dir: Path,
    settings: SettingsStore,
) -> dict[str, Any]:
    """Executa todas as checagens de postura de segurança do daemon."""
    try:
        config: ScopeFileConfig | None = load_scope_config(scope_file)
    except SCOPE_ERRORS:
        config = None

    checks = [
        _check_auth(settings),
        _check_state_dir(state_dir, settings.path),
        *_check_scope_security(config),
        *_check_webhooks_and_alerts(),
    ]
    counts = {
        "ok": sum(1 for c in checks if c["status"] == "ok"),
        "warn": sum(1 for c in checks if c["status"] == "warn"),
        "bad": sum(1 for c in checks if c["status"] == "bad"),
    }
    overall: CheckStatus = "bad" if counts["bad"] else "warn" if counts["warn"] else "ok"
    return {"overall": overall, "counts": counts, "checks": checks}
