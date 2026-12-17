# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Simulador read-only de roteamento, contexto AST e triagem (0 tokens, 0 containers)."""

from pathlib import Path
from typing import Any

from repromend.daemon.scope.ast_mapper import (
    build_scope_context,
    is_safe_repo_path,
    match_agent_for_file,
    normalize_repo_path,
)
from repromend.daemon.triage import external_fingerprint, triage_event
from repromend.schemas.config import ScopeFileConfig
from repromend.schemas.events import ErrorEvent
from repromend.sdk.sanitizer import build_fingerprint, clean_url, strip_url_secrets


def simulate_incident(
    *,
    repo_path: Path,
    state_dir: Path,
    config: ScopeFileConfig,
    culprit_file: str,
    exception_type: str = "ValueError",
    exception_message: str = "",
    culprit_function: str = "handler",
    exception_module: str | None = None,
    exception_url: str | None = None,
    exception_status_code: int | None = None,
) -> dict[str, Any]:
    """Simula o caminho completo de entrada sem gravar em disco nem acionar LLM/Docker."""
    safe_path = is_safe_repo_path(culprit_file)
    normalized_file = normalize_repo_path(culprit_file) if safe_path else culprit_file.strip()
    exc_type = (exception_type or "Exception").strip() or "Exception"
    func = (culprit_function or "handler").strip() or "handler"
    cleaned_url = clean_url(exception_url) if exception_url else None

    event = ErrorEvent(
        event_id="simulation",
        fingerprint=build_fingerprint(exc_type, normalized_file, func),
        exception_type=exc_type,
        exception_message=strip_url_secrets(exception_message or ""),
        culprit_file=normalized_file or "unknown",
        culprit_function=func,
        frames=[],
        exception_module=(exception_module or "").strip() or None,
        exception_url=cleaned_url,
        exception_status_code=exception_status_code,
    )

    agent = match_agent_for_file(event.culprit_file, config)
    diagnosis = triage_event(event, config)

    if diagnosis is not None:
        return {
            "decision": "external",
            "fingerprint": external_fingerprint(diagnosis),
            "safe_path": safe_path,
            "normalized_file": normalized_file,
            "agent": agent.name if agent else None,
            "diagnosis": diagnosis.model_dump(mode="json"),
            "reason": "Triagem classificou como falha de serviço externo (0 tokens de LLM).",
        }

    if not safe_path:
        return {
            "decision": "blocked",
            "fingerprint": event.fingerprint,
            "safe_path": False,
            "normalized_file": normalized_file,
            "agent": None,
            "reason": "Caminho inseguro (absoluto, unidade ou path traversal '..') recusado.",
        }

    if agent is None:
        return {
            "decision": "ignored",
            "fingerprint": event.fingerprint,
            "safe_path": True,
            "normalized_file": normalized_file,
            "agent": None,
            "reason": "Arquivo fora de todos os owner_paths declarados no agent-scope.yaml.",
        }

    context = build_scope_context(repo_path, agent, normalized_file, state_dir)
    memory_lines = [line for line in context.module_memory.splitlines() if line.strip()]
    return {
        "decision": "queued",
        "fingerprint": event.fingerprint,
        "safe_path": True,
        "normalized_file": normalized_file,
        "agent": agent.name,
        "reason": f"Incidente seria assumido pelo agente '{agent.name}'.",
        "scope": {
            "owner_paths": list(agent.owner_paths),
            "matched_files": list(context.scope_files),
            "culprit_found": bool(context.culprit_code),
            "read_only_files": list(context.read_only_signatures),
            "memory_notes": len(memory_lines),
            "guidance_rules": len(agent.guidance),
            "max_iterations": agent.guardrails.max_iterations,
            "max_files_modified": agent.guardrails.max_files_modified,
            "cooldown_minutes": agent.guardrails.cooldown_minutes,
            "lint_command": agent.lint_command,
            "unit_command": agent.test_commands.unit,
            "contract_command": agent.test_commands.contract,
        },
    }
