# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

from pathlib import Path

from repromend.daemon.orchestrator.loop import HealingOrchestrator
from repromend.daemon.scope.ast_mapper import match_agent_for_file
from repromend.schemas.config import (
    AgentScopeConfig,
    GuardrailsConfig,
    ScopeFileConfig,
    TestCommandsConfig,
)
from repromend.sdk.sanitizer import build_fingerprint, redact_value


def test_redact_nested_sensitive_fields() -> None:
    payload = {
        "cliente": {"nome": "Teste", "cpf": "123.456.789-00"},
        "auth": {"password": "segredo", "token_acesso": "xyz"},
        "itens": [{"sku": "A1", "api_key": "k-999"}],
    }
    cleaned = redact_value(payload, extra_keys={"token_acesso"})

    assert cleaned["cliente"]["nome"] == "Teste"
    assert cleaned["cliente"]["cpf"] == "[REDACTED]"
    assert cleaned["auth"]["password"] == "[REDACTED]"
    assert cleaned["auth"]["token_acesso"] == "[REDACTED]"
    assert cleaned["itens"][0]["api_key"] == "[REDACTED]"


def test_fingerprint_is_deterministic() -> None:
    fp1 = build_fingerprint("ValueError", "app/modules/estoque/service.py", "baixar_saldo")
    fp2 = build_fingerprint("ValueError", "app/modules/estoque/service.py", "baixar_saldo")
    fp3 = build_fingerprint("KeyError", "app/modules/estoque/service.py", "baixar_saldo")

    assert fp1 == fp2
    assert fp1 != fp3


def test_scope_routing_and_guardrail_blocks_out_of_scope_edits() -> None:
    agent = AgentScopeConfig(
        name="estoque-guardian",
        owner_paths=["app/modules/estoque/**"],
        test_commands=TestCommandsConfig(unit="pytest tests/estoque"),
        guardrails=GuardrailsConfig(max_files_modified=2),
    )
    cfg = ScopeFileConfig(agents=[agent])

    assert match_agent_for_file("app/modules/estoque/service.py", cfg) == agent
    assert match_agent_for_file("app/modules/financeiro/fatura.py", cfg) is None

    orchestrator = HealingOrchestrator(
        model="mock",
        runner=None,
        state_dir=Path(".repromend"),  # type: ignore[arg-type]
    )

    assert (
        orchestrator._validate_guardrails({"app/modules/estoque/service.py": "x = 1"}, agent)
        is None
    )

    err = orchestrator._validate_guardrails({"app/modules/auth/jwt.py": "pass"}, agent)
    assert err is not None and "owner_paths" in err

    traversal_err = orchestrator._validate_guardrails(
        {"app/modules/estoque/../../core/security.py": "pass"}, agent
    )
    assert traversal_err is not None and "traversal" in traversal_err
