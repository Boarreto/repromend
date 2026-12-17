# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""Configurações de conexão que o painel pode mudar: modelo, GitHub e alertas.

Ordem de precedência de cada valor: o que foi salvo pelo painel, depois a variável de
ambiente, depois o padrão. O arquivo fica na pasta de estado do daemon (`settings.json`,
fora do repositório alvo e do Git) e, no Linux/macOS, só o dono do processo lê.

As chaves nunca saem do daemon: a API do painel devolve só "configurada" e os 4 últimos
caracteres. Nada aqui escreve em `os.environ`: quem precisa de um valor pede a este módulo.

O painel guarda vários modelos (`llm_models`), cada um com a sua chave e o seu servidor. O
que está em uso fica também nos campos `llm_*`, que é o que o resto do daemon lê: trocar de
modelo copia a ligação dele para lá.
"""

import json
import os
import re
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from repromend.schemas.config import DEFAULT_LLM_MODEL

Source = Literal["painel", "ambiente", "padrão"]

_URL = re.compile(r"https?://[^\s]+", re.IGNORECASE)
_REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
# Formato do LiteLLM: provedor/modelo (ex.: gemini/gemini-3.5-flash).
# Sem o provedor, a chamada falha.
# provedor/modelo, conferido em duas partes de tamanho fixo: sem `*` seguido de outro
# trecho que aceite os mesmos caracteres, a checagem é linear em qualquer texto.
_MODEL_PROVIDER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,49}")
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,149}")
MAX_SECRET_CHARS = 500
MAX_SAVED_MODELS = 30
_MODEL_FIELDS = ("llm_model", "llm_api_key", "llm_api_base")


@dataclass(frozen=True)
class ModelAccess:
    """Como falar com um modelo salvo. Vazio: vale a variável de ambiente do provedor."""

    api_key: str | None = None
    api_base: str | None = None


@dataclass(frozen=True)
class Field:
    name: str
    env: str | None
    label: str
    group: Literal["llm", "github", "alerts", "app"]
    secret: bool = False
    default: str | None = None
    kind: Literal["text", "url", "bool", "choice", "repo", "ref", "model"] = "text"
    choices: tuple[str, ...] = ()


FIELDS: tuple[Field, ...] = (
    Field("llm_model", "LLM_MODEL", "Modelo", "llm", default=DEFAULT_LLM_MODEL, kind="model"),
    Field("llm_api_key", None, "Chave da API do modelo", "llm", secret=True),
    Field("llm_api_base", "LLM_API_BASE", "Servidor do modelo (opcional)", "llm", kind="url"),
    Field("github_token", "GITHUB_TOKEN", "Token do GitHub", "github", secret=True),
    Field("github_repo", "GITHUB_REPO", "Repositório (dono/nome)", "github", kind="repo"),
    Field(
        "github_base_branch",
        "GITHUB_BASE_BRANCH",
        "Branch base",
        "github",
        default="main",
        kind="ref",
    ),
    Field(
        "pr_dry_run",
        "REPROMEND_PR_DRY_RUN",
        "Só rascunho (não abrir PR)",
        "github",
        default="false",
        kind="bool",
    ),
    Field(
        "alert_webhook_url",
        "REPROMEND_ALERT_WEBHOOK_URL",
        "URL do webhook",
        "alerts",
        secret=True,
        kind="url",
    ),
    Field("alert_token", "REPROMEND_ALERT_TOKEN", "Token do webhook", "alerts", secret=True),
    Field(
        "alert_detail",
        "REPROMEND_ALERT_DETAIL",
        "Detalhe no alerta",
        "alerts",
        default="masked",
        kind="choice",
        choices=("masked", "minimal", "full"),
    ),
    Field("public_url", "REPROMEND_PUBLIC_URL", "Endereço público do painel", "app", kind="url"),
)
FIELD_BY_NAME = {field.name: field for field in FIELDS}
FIELD_BY_ENV = {field.env: field for field in FIELDS if field.env}

# A chave do modelo também é lida da variável do provedor, como faz o LiteLLM.
_PROVIDER_KEY_ENV = {
    "anthropic/": "ANTHROPIC_API_KEY",
    "openai/": "OPENAI_API_KEY",
    "gemini/": "GEMINI_API_KEY",
}
_EXTRA_SECRET_ENVS = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GITHUB_TOKEN",
    "REPROMEND_TOKEN",
    "REPROMEND_ALERT_TOKEN",
    "REPROMEND_GITHUB_WEBHOOK_SECRET",
    "REPROMEND_SENTRY_WEBHOOK_SECRET",
)


def _restrict_windows_acl(path: Path) -> None:
    """No Windows, `0o600` não restringe NTFS: limita leitura/escrita ao usuário atual."""
    if os.name != "nt":
        return
    user = (os.getenv("USERNAME") or "").strip()
    if not user:
        return
    try:
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(R,W)"],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return


def provider_key_env(model: str) -> str | None:
    for prefix, env in _PROVIDER_KEY_ENV.items():
        if model.startswith(prefix):
            return env
    return None


# Nomes que só um provedor usa. O prefixo "models/" é como o Google AI Studio mostra os dele.
_KNOWN_MODELS = (
    (re.compile(r"(?:models/)?(gemini-.+)"), "gemini"),
    (re.compile(r"(claude-.+)"), "anthropic"),
    (re.compile(r"((?:gpt|chatgpt)-.+)"), "openai"),
)


def complete_model_name(value: str) -> str:
    """Põe o provedor na frente quando o nome do modelo não deixa dúvida de qual é."""
    for pattern, provider in _KNOWN_MODELS:
        match = pattern.fullmatch(value)
        if match:
            return f"{provider}/{match.group(1)}"
    return value


def mask(value: str) -> str:
    return f"…{value[-4:]}" if len(value) > 8 else "…"


def _is_model_name(value: str) -> bool:
    provider, slash, name = value.partition("/")
    return bool(slash and _MODEL_PROVIDER.fullmatch(provider) and _MODEL_NAME.fullmatch(name))


def _validate(field: Field, value: str) -> str:
    value = value.strip()
    if field.secret:
        if len(value) > MAX_SECRET_CHARS or any(c in value for c in "\r\n\t"):
            raise ValueError(f"{field.label}: valor inválido")
    if field.kind == "url":
        if not _URL.fullmatch(value):
            raise ValueError(f"{field.label}: use uma URL http(s)")
        try:
            parts = urlsplit(value)
        except ValueError as exc:
            raise ValueError(f"{field.label}: URL inválida") from exc
        if not field.secret and (parts.username is not None or parts.password is not None):
            raise ValueError(f"{field.label}: não inclua usuário ou senha na URL")
    if field.kind == "repo" and not _REPO.fullmatch(value):
        raise ValueError(f"{field.label}: use o formato dono/nome")
    if field.kind == "ref" and (not _REF.fullmatch(value) or ".." in value):
        raise ValueError(f"{field.label}: nome de branch inválido")
    if field.kind == "model":
        value = complete_model_name(value)
    if field.kind == "model" and not _is_model_name(value):
        raise ValueError(
            f"{field.label}: use provedor/modelo, por exemplo gemini/gemini-3.5-flash "
            "ou anthropic/claude-sonnet-5-5"
        )
    if field.kind == "bool":
        if value.lower() not in ("true", "false"):
            raise ValueError(f"{field.label}: use true ou false")
        value = value.lower()
    if field.kind == "choice" and value not in field.choices:
        raise ValueError(f"{field.label}: use {', '.join(field.choices)}")
    return value


def _provider(model: str) -> str:
    return model.partition("/")[0]


def _read_models(raw: Any) -> dict[str, ModelAccess]:
    models: dict[str, ModelAccess] = {}
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("model"), str):
            continue
        key, base = item.get("api_key"), item.get("api_base")
        models[item["model"]] = ModelAccess(
            key if isinstance(key, str) and key else None,
            base if isinstance(base, str) and base else None,
        )
    return models


def _effective_model(data: dict[str, str]) -> str:
    return data.get("llm_model") or (os.getenv("LLM_MODEL") or "").strip() or DEFAULT_LLM_MODEL


def _access(data: dict[str, str]) -> ModelAccess:
    return ModelAccess(data.get("llm_api_key"), data.get("llm_api_base"))


def _known_key(models: dict[str, ModelAccess], model: str, api_base: str | None) -> str | None:
    """Chave de outro modelo do mesmo provedor e servidor: a conta é a mesma.

    Com o servidor diferente não serve: a chave de um iria parar no outro.
    """
    for other, access in models.items():
        if (
            access.api_key
            and _provider(other) == _provider(model)
            and access.api_base == api_base
        ):
            return access.api_key
    return None


def _remember(models: dict[str, ModelAccess], data: dict[str, str]) -> None:
    """Guarda na lista a ligação do modelo em uso."""
    if any(data.get(name) for name in _MODEL_FIELDS):
        models[_effective_model(data)] = _access(data)


def _put(data: dict[str, str], model: str, access: ModelAccess) -> None:
    for name, value in zip(
        _MODEL_FIELDS, (model, access.api_key, access.api_base), strict=True
    ):
        if value:
            data[name] = value
        else:
            data.pop(name, None)


class SettingsStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        raw = self._read()
        self._saved = {
            k: v for k, v in raw.items() if k in FIELD_BY_NAME and isinstance(v, str) and v
        }
        self._models = _read_models(raw.get("llm_models"))
        # Arquivo de antes da lista: o modelo que já estava salvo entra nela.
        _remember(self._models, self._saved)

    def _read(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _commit(self, data: dict[str, str], models: dict[str, ModelAccess]) -> None:
        saved_models = [
            {"model": model, "api_key": access.api_key, "api_base": access.api_base}
            for model, access in models.items()
        ]
        self._write({**data, "llm_models": saved_models})
        self._saved, self._models = data, models

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        # 0600 desde a criação: a chave nunca fica legível por outro usuário da máquina.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, self.path)
        _restrict_windows_acl(self.path)

    def resolve(self, name: str) -> tuple[str | None, Source | None]:
        field = FIELD_BY_NAME[name]
        saved = self._saved.get(name)
        if saved:
            return saved, "painel"
        env_name = field.env
        if name == "llm_api_key":
            env_name = provider_key_env(self.get("llm_model") or "")
        env_value = (os.getenv(env_name) or "").strip() if env_name else ""
        if name == "llm_api_base" and not self._env_base_applies():
            env_value = ""
        if env_value:
            return env_value, "ambiente"
        if field.default is not None:
            return field.default, "padrão"
        return None, None

    def _env_base_applies(self) -> bool:
        """LLM_API_BASE é o servidor do LLM_MODEL do ambiente.

        Com outro provedor escolhido no painel, a chave dele iria parar nesse servidor.
        """
        env_model = (os.getenv("LLM_MODEL") or "").strip()
        return not env_model or _provider(env_model) == _provider(_effective_model(self._saved))

    def get(self, name: str) -> str | None:
        return self.resolve(name)[0]

    def get_bool(self, name: str) -> bool:
        return (self.get(name) or "").lower() == "true"

    def lookup_env(self, env_name: str) -> str | None:
        """Valor efetivo pelo nome da variável de ambiente (para quem já lia o ambiente)."""
        field = FIELD_BY_ENV.get(env_name)
        return self.get(field.name) if field else os.getenv(env_name)

    def update(self, changes: dict[str, Any]) -> None:
        """Grava os campos dados. Valor vazio ou None apaga o salvo (volta ao ambiente)."""
        clean: dict[str, str | None] = {}
        for name, value in changes.items():
            field = FIELD_BY_NAME.get(name)
            if field is None:
                raise ValueError(f"campo desconhecido: {name}")
            if value is None or (isinstance(value, str) and not value.strip()):
                clean[name] = None
            elif isinstance(value, bool) and field.kind == "bool":
                clean[name] = "true" if value else "false"
            elif isinstance(value, str):
                clean[name] = _validate(field, value)
            else:
                raise ValueError(f"{field.label}: valor inválido")
        with self._lock:
            data, models = dict(self._saved), dict(self._models)
            before = _effective_model(data)
            for name, value in clean.items():
                if value is None:
                    data.pop(name, None)
                else:
                    data[name] = value
            after = _effective_model(data)
            if after != before:
                # A chave é de cada provedor: ao trocar o modelo, a antiga não vai junto.
                known = models.get(after)
                if "llm_api_base" not in clean:
                    same = _provider(after) == _provider(before)
                    base = known.api_base if known else data.get("llm_api_base") if same else None
                    data.pop("llm_api_base", None)
                    if base:
                        data["llm_api_base"] = base
                if "llm_api_key" not in clean:
                    key = self._key_for(models, after, data.get("llm_api_base"))
                    data.pop("llm_api_key", None)
                    if key:
                        data["llm_api_key"] = key
            if clean.keys() & set(_MODEL_FIELDS):
                _remember(models, data)
            self._commit(data, models)

    @staticmethod
    def _key_for(
        models: dict[str, ModelAccess], model: str, api_base: str | None
    ) -> str | None:
        known = models.get(model)
        if known and known.api_key and known.api_base == api_base:
            return known.api_key
        return _known_key(models, model, api_base)

    # --- Modelos salvos ---

    def save_model(
        self, model: str, api_key: str | None = None, api_base: str | None = None
    ) -> str:
        """Acrescenta ou atualiza um modelo e devolve o nome completo (provedor/modelo).

        Sem `api_key`, fica a chave que ele já tinha ou a de outro modelo do mesmo provedor.
        """
        model = _validate(FIELD_BY_NAME["llm_model"], model)
        key = (
            _validate(FIELD_BY_NAME["llm_api_key"], api_key)
            if api_key and api_key.strip()
            else None
        )
        base = (
            _validate(FIELD_BY_NAME["llm_api_base"], api_base)
            if api_base and api_base.strip()
            else None
        )
        with self._lock:
            data, models = dict(self._saved), dict(self._models)
            if model not in models and len(models) >= MAX_SAVED_MODELS:
                raise ValueError(f"Limite de {MAX_SAVED_MODELS} modelos salvos. Remova algum.")
            models[model] = ModelAccess(key or self._key_for(models, model, base), base)
            if model == _effective_model(data):
                _put(data, model, models[model])
            self._commit(data, models)
        return model

    def activate_model(self, model: str) -> None:
        with self._lock:
            data, models = dict(self._saved), dict(self._models)
            if model not in models:
                raise ValueError("Este modelo não está na lista.")
            before = _effective_model(data)
            if before not in models and (os.getenv("LLM_MODEL") or "").strip():
                # O modelo que veio do ambiente entra na lista, para dar para voltar a ele.
                models[before] = ModelAccess(None, self.get("llm_api_base"))
            _put(data, model, models[model])
            self._commit(data, models)

    def remove_model(self, model: str) -> None:
        with self._lock:
            models = dict(self._models)
            if model not in models:
                raise ValueError("Este modelo não está na lista.")
            if model == _effective_model(self._saved):
                raise ValueError("Este modelo está em uso. Escolha outro antes de remover.")
            del models[model]
            self._commit(dict(self._saved), models)

    def model_access(self, model: str) -> ModelAccess:
        """Chave e servidor de um modelo salvo, com a variável do provedor como reserva."""
        access = self._models.get(model, ModelAccess())
        env_name = provider_key_env(model)
        env_key = (os.getenv(env_name) or "").strip() if env_name else ""
        return ModelAccess(access.api_key or env_key or None, access.api_base)

    def has_model(self, model: str) -> bool:
        return model in self._models

    def secret_values(self) -> list[str]:
        """Toda chave conhecida (painel, modelos salvos e variáveis de ambiente) para redação."""
        values: list[str | None] = [self.get(field.name) for field in FIELDS if field.secret]
        values += [access.api_key for access in self._models.values()]
        for env_name in _EXTRA_SECRET_ENVS:
            val = (os.getenv(env_name) or "").strip()
            if val:
                values.append(val)
        return list(dict.fromkeys(value for value in values if value))

    def models_view(self) -> list[dict[str, Any]]:
        """Os modelos salvos e o que está em uso, sem nenhuma chave por inteiro."""
        active = _effective_model(self._saved)
        names = [*self._models, *([] if active in self._models else [active])]
        view = []
        for name in names:
            access = self.model_access(name)
            if name == active:
                access = ModelAccess(self.get("llm_api_key"), self.get("llm_api_base"))
            manual = _provider(name) == "manual"
            view.append(
                {
                    "model": name,
                    "active": name == active,
                    "saved": name in self._models,
                    "manual": manual,
                    "ready": manual or bool(access.api_key or access.api_base),
                    "key": mask(access.api_key) if access.api_key else None,
                    "api_base": access.api_base,
                }
            )
        return view

    def public_view(self) -> list[dict[str, Any]]:
        """O que o painel mostra: valores comuns por inteiro, chaves só mascaradas."""
        view = []
        for field in FIELDS:
            value, source = self.resolve(field.name)
            view.append(
                {
                    "name": field.name,
                    "label": field.label,
                    "group": field.group,
                    "secret": field.secret,
                    "kind": field.kind,
                    "choices": list(field.choices),
                    "env": field.env
                    or provider_key_env(self.get("llm_model") or "")
                    or "variável do provedor",
                    "configured": bool(value),
                    "source": source,
                    "value": (mask(value) if value else None) if field.secret else value,
                }
            )
        return view
