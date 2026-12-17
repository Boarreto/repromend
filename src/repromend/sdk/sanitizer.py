# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import hashlib
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus, urlsplit

DEFAULT_SENSITIVE_KEYS = {
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "cookie",
    "api_key",
    "apikey",
    "cpf",
    "cnpj",
    "credit_card",
    "cvv",
    "senha",
    "credential",
    "session",
    "private_key",
    "access_key",
    "jwt",
    "bearer",
    "csrf",
    "xsrf",
    "refresh",
    "oauth",
    "supabase_key",
    "service_role",
    "anon_key",
    "x_auth",
}


def _normalize_key(key: object) -> str:
    """Compara chaves sem diferenciar maiúsculas, hífen, ponto ou espaço.

    Cabeçalhos usam hífen ("X-API-Key", "api-key") e a lista usa sublinhado ("api_key"):
    sem isso, a chave de API passava sem redação.
    """
    return str(key).lower().replace("-", "_").replace(".", "_").replace(" ", "_")


def _has_sensitive_key(text: object, extra_keys: set[str] | None) -> bool:
    normalized = _normalize_key(text)
    keys = DEFAULT_SENSITIVE_KEYS | set(extra_keys or set())
    return any(_normalize_key(key) in normalized for key in keys)


# Padrões de chaves de API, tokens, JWTs e blocos de chave privada que podem aparecer
# em mensagens de exceção, corpos genéricos ou código proposto pelo LLM.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "chave privada PEM",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----"
            r"[\s\S]{1,16000}?"
            r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----"
        ),
    ),
    ("chave Anthropic", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{12,200}\b")),
    (
        "chave OpenAI",
        re.compile(r"\bsk-(?:proj-|svcacct-|live-|test-)?[A-Za-z0-9_-]{20,200}\b"),
    ),
    ("chave Google/Gemini", re.compile(r"\bAIza[0-9A-Za-z_-]{30,80}\b")),
    (
        "token GitHub",
        re.compile(
            r"\b(?:(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,100}"
            r"|github_pat_[A-Za-z0-9_]{20,120})\b"
        ),
    ),
    ("token Slack", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,120}\b")),
    ("chave AWS", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "JWT",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,500}\.eyJ[A-Za-z0-9_-]{8,2000}\.[A-Za-z0-9_-]{8,500}\b"),
    ),
    (
        "cabeçalho Bearer/Basic",
        re.compile(
            r"(?i)(?:\bAuthorization\s*[:=]\s*(?:Bearer|Basic)\s+|\bBearer\s+)"
            r"[A-Za-z0-9._~+/-]{16,500}=*"
        ),
    ),
)

# Credenciais em URLs de banco, cache, fila ou HTTP ("postgresql://user:pass@host", "https://...").
_URL_SCHEME = (
    r"(?:https?|wss?|ftps?|postgres(?:ql)?(?:\+[a-z0-9_.-]{1,20})?|"
    r"mysql(?:\+[a-z0-9_.-]{1,20})?|mariadb(?:\+[a-z0-9_.-]{1,20})?|"
    r"rediss?|amqps?|mongodb(?:\+srv)?|mssql(?:\+[a-z0-9_.-]{1,20})?)"
)
_URL_WITH_USERINFO = re.compile(
    rf"{_URL_SCHEME}://[^\s'\"<>/@]{{1,200}}@[^\s'\"<>?#]{{1,200}}",
    re.IGNORECASE,
)


def redact_secret_patterns(text: str) -> str:
    """Redige chaves de API, tokens, JWTs e chaves privadas no meio de um texto livre."""
    if not text:
        return text
    cleaned = text
    for _, pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned


def find_secret_patterns(text: str, extra_secrets: Iterable[str] = ()) -> list[str]:
    """Devolve rótulos dos segredos encontrados em `text` (sem devolver o valor do segredo)."""
    if not text:
        return []
    found: list[str] = []
    if _URL_WITH_USERINFO.search(text):
        found.append("credencial em URL")
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            found.append(label)
    for secret in extra_secrets:
        if isinstance(secret, str) and len(secret) >= 8 and secret in text:
            found.append("chave configurada no daemon")
            break
    return found


def scrub_secrets(text: str, known_secrets: Iterable[str] = (), *, max_chars: int = 400) -> str:
    """Remove valores conhecidos, segredos de URL e padrões de chave de API de uma mensagem."""
    cleaned = text
    for secret in known_secrets:
        if isinstance(secret, str) and len(secret) >= 6:
            cleaned = cleaned.replace(secret, "…")
    cleaned = strip_url_secrets(cleaned)
    cleaned = redact_secret_patterns(cleaned)
    return cleaned[:max_chars] if max_chars > 0 else cleaned


def redact_value(data: Any, extra_keys: set[str] | None = None) -> Any:
    if isinstance(data, dict):
        cleaned: dict[str, Any] = {}
        for key, value in data.items():
            if _has_sensitive_key(key, extra_keys):
                cleaned[key] = "[REDACTED]"
            else:
                cleaned[key] = redact_value(value, extra_keys)
        return cleaned

    if isinstance(data, list):
        return [redact_value(item, extra_keys) for item in data]

    if isinstance(data, str):
        return redact_secret_patterns(strip_url_secrets(data))

    return data


def _is_form_body(text: str) -> bool:
    """Corpo de formulário: "campo=valor&campo=valor", sem espaço nem quebra de linha."""
    first_name, sep, _ = text.partition("=")
    if not first_name or not sep or any(char in first_name for char in "{[<&"):
        return False
    return not any(char.isspace() for char in text)


def redact_body(body: Any, extra_keys: set[str] | None = None) -> Any:
    """`redact_value` para o corpo da requisição, que também pode ser só texto.

    Num formulário, troca o valor dos campos sensíveis. Em qualquer outro texto (JSON
    cortado pelo limite de tamanho, multipart) não dá para saber onde o valor termina:
    se ele cita um campo sensível, o corpo inteiro sai.
    """
    if not isinstance(body, str):
        return redact_value(body, extra_keys)
    if _is_form_body(body):
        pairs = [pair.partition("=") for pair in body.split("&")]
        return "&".join(
            f"{name}=[REDACTED]"
            if _has_sensitive_key(unquote_plus(f"{name}={value}"), extra_keys)
            else name + sep + redact_secret_patterns(strip_url_secrets(value))
            for name, sep, value in pairs
        )
    if _has_sensitive_key(body, extra_keys):
        return "[REDACTED]"
    return redact_secret_patterns(strip_url_secrets(body))


# Quadros de fora da aplicação (bibliotecas, stdlib) vão sem o caminho absoluto da máquina:
# só "<external>/" mais o trecho depois de site-packages, ou o nome do arquivo.
EXTERNAL_PREFIX = "<external>/"


def normalize_path(filename: str, app_root: Path) -> str:
    path = Path(filename)
    try:
        relative = path.resolve().relative_to(app_root.resolve()).as_posix()
    except (ValueError, OSError):
        relative = None
    if relative is not None and "site-packages" not in Path(relative).parts:
        return relative
    parts = path.as_posix().split("/")
    if "site-packages" in parts:
        tail = parts[len(parts) - parts[::-1].index("site-packages") :]
        return EXTERNAL_PREFIX + "/".join(tail)
    return EXTERNAL_PREFIX + path.name


# Chaves de API costumam ir na query string ("?api_key=...") e senhas de banco/cache no
# userinfo ("postgresql://user:pass@host"): URLs saem sem query, fragmento e usuário/senha.
_URL_EXTRAS = re.compile(
    rf"({_URL_SCHEME}://)(?:[^\s'\"<>/@]+@)?([^\s'\"<>?#]+)"
    r"(?:[?#](?:[^\s'\"<>]*[^\s'\"<>.,;:!)\]])?)?",
    re.IGNORECASE,
)


def strip_url_secrets(text: str) -> str:
    """Tira query string, fragmento e usuário/senha de URLs (HTTP, Postgres, Redis, AMQP...)."""
    if "://" not in text:
        return text
    return _URL_EXTRAS.sub(r"\1\2", text)


# Dados pessoais que aparecem em mensagens de erro ("cliente joao@x.com não encontrado",
# "CPF 123.456.789-09 inválido"). A ordem importa: CNPJ antes de CPF, cartão antes de
# telefone. O IP vem depois de URL/e-mail para não cortar hosts.
# O limite de 64 (o da parte local de um e-mail) evita tempo quadrático em textos longos.
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_CNPJ = re.compile(r"(?<![\d.])\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2}(?![\d.])")
_CPF = re.compile(r"(?<![\d.])\d{3}\.?\d{3}\.?\d{3}-?\d{2}(?![\d.])")
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_PHONE = re.compile(
    r"(?<!\d)(?:\+?55[\s-]?)?\(?\d{2}\)?[\s-]?9?\d{4}[\s-]\d{4}(?!\d)"
    r"|\+\d{1,3}[\s-]?\(?\d{2,3}\)?[\s-]?\d{4,5}[\s-]?\d{4}(?!\d)"
)
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")


def _luhn_ok(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def _mask_card(match: re.Match[str]) -> str:
    digits = re.sub(r"\D", "", match.group(0))
    return "[cartão]" if 13 <= len(digits) <= 19 and _luhn_ok(digits) else match.group(0)


def mask_personal_data(text: str) -> str:
    """Troca e-mail, CPF, CNPJ, cartão, telefone e IP por marcadores ([email], [cpf]...)."""
    text = _EMAIL.sub("[email]", text)
    text = _CNPJ.sub("[cnpj]", text)
    text = _CARD.sub(_mask_card, text)
    text = _CPF.sub("[cpf]", text)
    text = _PHONE.sub("[telefone]", text)
    return _IPV4.sub("[ip]", text)


def mask_personal_values(data: Any) -> Any:
    """`mask_personal_data` em todos os textos de uma estrutura (dicts e listas)."""
    if isinstance(data, dict):
        return {key: mask_personal_values(value) for key, value in data.items()}
    if isinstance(data, list):
        return [mask_personal_values(item) for item in data]
    if not isinstance(data, str):
        return data
    # Em formulários o "@" vem como "%40": confere também o texto decodificado.
    decoded = unquote_plus(data)
    masked = mask_personal_data(decoded)
    return masked if masked != decoded else data


def clean_url(value: object) -> str | None:
    """`esquema://host[:porta]/caminho`, sem query, fragmento nem credenciais."""
    try:
        parts = urlsplit(str(value))
        port = parts.port
    except ValueError:
        return None
    if not parts.scheme or not parts.hostname:
        return None
    netloc = parts.hostname + (f":{port}" if port else "")
    return f"{parts.scheme}://{netloc}{parts.path}"


def is_app_frame(filename: str) -> bool:
    """Quadro do código da própria aplicação (candidato a arquivo culpado)."""
    return not filename.startswith(EXTERNAL_PREFIX) and filename != "unknown"


def build_fingerprint(exception_type: str, culprit_file: str, culprit_function: str) -> str:
    raw = f"{exception_type}:{culprit_file}:{culprit_function}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
