# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from repromend.schemas.proactive import ProactiveConfig

DEFAULT_LLM_MODEL = "anthropic/claude-sonnet-5-5"
# Limites de `guidance`: as regras voltam ao prompt em todo ciclo.
MAX_GUIDANCE_RULES = 30
MAX_GUIDANCE_CHARS = 400


class PostgresServiceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image: str = "postgres:16-alpine"
    tmpfs: bool = True
    tmpfs_size: str = "256m"
    db: str = "erp_test"
    user: str = "test"
    password: str = "test"


class SandboxConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_image: str = "python:3.12-slim"
    network_access: bool = False
    mem_limit: str = "1g"
    cpu_cores: float = 1.0
    timeout_seconds: int = Field(
        default=120,
        ge=1,
        description="Limite de tempo de cada comando (setup, lint e cada etapa de teste).",
    )
    postgres: PostgresServiceConfig | None = None
    setup_commands: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Variáveis extras para o container da aplicação. Vencem as geradas pelo runner "
            "(DATABASE_URL e REPROMEND_PG_*)."
        ),
    )


class TestCommandsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repro_dir: str = "tests/regressions"
    unit: str
    contract: str | None = None


class GuardrailsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_iterations: int = Field(default=4, ge=1, le=10)
    max_files_modified: int = Field(default=3, ge=1, le=10)
    cooldown_minutes: int = Field(default=20, ge=1)
    require_repro_test: bool = True
    auto_merge: bool = False


class AgentScopeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    owner_paths: list[str] = Field(min_length=1)
    read_only_context: list[str] = Field(default_factory=list)
    test_commands: TestCommandsConfig
    lint_command: str | None = None
    guardrails: GuardrailsConfig = Field(default_factory=GuardrailsConfig)
    proactive: ProactiveConfig = Field(default_factory=ProactiveConfig)
    guidance: list[Annotated[str, StringConstraints(max_length=MAX_GUIDANCE_CHARS)]] = Field(
        default_factory=list,
        max_length=MAX_GUIDANCE_RULES,
        description=(
            "Regras do projeto para o agente (ex.: 'trave antes de ler', 'cálculo só na "
            "API'). Vão para o prompt do teste e do patch como regras de quem mantém o "
            "repositório, não como dado externo."
        ),
    )


class ExternalServiceConfig(BaseModel):
    """Serviço de terceiros (API, banco gerenciado...) e o que fazer quando ele falha.

    Com só `hosts`, o serviço é reconhecido quando uma falha de rede ou de disponibilidade
    (timeout, conexão recusada, HTTP 429/5xx, banco inacessível) acontece num desses
    hosts. Com `exception_types` ou `message_contains`, essas regras bastam (somadas a
    `hosts`, se houver).
    """

    name: str
    model_config = ConfigDict(extra="forbid")

    hosts: list[str] = Field(
        default_factory=list,
        description='Hosts, aceitando curinga: "api.recebedor.com.br", "*.supabase.co".',
    )
    exception_types: list[str] = Field(
        default_factory=list,
        description='Tipos de exceção, curtos ou com módulo: "ReadTimeout", "httpx.ReadTimeout".',
    )
    message_contains: list[str] = Field(
        default_factory=list,
        description="Trechos da mensagem de erro (sem diferenciar maiúsculas).",
    )
    diagnosis: str | None = None
    action: str

    @model_validator(mode="after")
    def _has_a_rule(self) -> "ExternalServiceConfig":
        if not (self.hosts or self.exception_types or self.message_contains):
            raise ValueError(
                f"external_services '{self.name}': declare hosts, exception_types ou "
                "message_contains"
            )
        return self


class ScopeFileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    agents: list[AgentScopeConfig] = Field(min_length=1)
    # Triagem: erros de terceiros viram alerta com a ação a tomar, sem LLM nem PR.
    external_services: list[ExternalServiceConfig] = Field(default_factory=list)
    builtin_external_rules: bool = True


def load_scope_config(path: str | Path = "agent-scope.yaml") -> ScopeFileConfig:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return ScopeFileConfig.model_validate(raw)
