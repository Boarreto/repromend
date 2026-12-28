# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Consumo de tokens do mês, com aviso quando chega perto do limite configurado.

Conta só o que o próprio ReproMend gastou, pelo `usage` que o provedor devolve em
cada resposta. A cota que resta na conta do provedor não é consultada: quando ele
recusa por limite (429), o momento fica registrado e o painel avisa.

Por padrão o limite só avisa. Com `REPROMEND_TOKEN_BUDGET_BLOCK=true`, ao atingi-lo o
ReproMend para de chamar o modelo até o mês virar ou o limite aumentar.
"""

import json
import logging
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger("repromend.tokens")

BUDGET_ENV = "REPROMEND_MONTHLY_TOKEN_BUDGET"
BLOCK_ENV = "REPROMEND_TOKEN_BUDGET_BLOCK"
FILE_NAME = "token_usage.json"
WARN_PERCENT = 80
# Recusa por limite mais antiga que isto deixa de ser avisada.
RATE_LIMIT_NOTICE_SECONDS = 24 * 3600

# Um só lock para o processo: cada ciclo cria o seu `TokenUsageStore` sobre o mesmo arquivo.
_LOCK = threading.Lock()


def monthly_budget() -> int | None:
    """Limite mensal de tokens, se houver um número inteiro positivo na variável."""
    raw = os.environ.get(BUDGET_ENV, "").strip().replace("_", "")
    return int(raw) if raw.isdecimal() and int(raw) > 0 else None


def budget_blocks() -> bool:
    """O limite barra chamadas novas? Só quando pedido; sem limite válido, nunca."""
    return os.environ.get(BLOCK_ENV, "").strip().lower() == "true" and monthly_budget() is not None


class TokenBudgetExceeded(RuntimeError):
    """O limite do mês acabou e o usuário pediu para não chamar mais o modelo."""


def _current_month() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


def _percent(total: int, budget: int | None) -> int | None:
    return total * 100 // budget if budget else None


class TokenUsageStore:
    def __init__(self, state_dir: str | Path) -> None:
        self.path = Path(state_dir) / FILE_NAME

    def _read(self) -> dict[str, Any]:
        """Os números do mês corrente; mês novo, arquivo ausente ou estragado começam do zero."""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        same_month = raw.get("month") == _current_month()

        def count(key: str) -> int:
            value = raw.get(key)
            return value if same_month and isinstance(value, int) else 0

        limited = raw.get("rate_limited_at")
        return {
            "month": _current_month(),
            "prompt_tokens": count("prompt_tokens"),
            "completion_tokens": count("completion_tokens"),
            "calls": count("calls"),
            "rate_limited_at": limited if isinstance(limited, int | float) else None,
        }

    def _write(self, data: dict[str, Any]) -> None:
        """Falha de disco não pode derrubar um ciclo de correção: só é registrada."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            logger.warning("Não foi possível gravar o consumo de tokens: %s", type(exc).__name__)

    def record(self, prompt_tokens: int, completion_tokens: int) -> None:
        budget = monthly_budget()
        with _LOCK:
            data = self._read()
            before = _percent(data["prompt_tokens"] + data["completion_tokens"], budget)
            data["prompt_tokens"] += max(0, prompt_tokens)
            data["completion_tokens"] += max(0, completion_tokens)
            data["calls"] += 1
            total = data["prompt_tokens"] + data["completion_tokens"]
            self._write(data)
        after = _percent(total, budget)
        if before is None or after is None:
            return
        # Um aviso no terminal por limiar cruzado, não um por chamada.
        for threshold in (100, WARN_PERCENT):
            if before < threshold <= after:
                logger.warning(
                    "Consumo de tokens do mês em %s%% do limite (%s de %s)", after, total, budget
                )
                break

    def ensure_budget(self) -> None:
        """Barra a próxima chamada quando o limite acabou e o bloqueio está ligado.

        A chamada que cruza o limite ainda acontece: o gasto só é conhecido na resposta.
        """
        if not budget_blocks():
            return
        budget = monthly_budget()
        with _LOCK:
            data = self._read()
        total = data["prompt_tokens"] + data["completion_tokens"]
        if budget is not None and total >= budget:
            raise TokenBudgetExceeded(
                f"Limite mensal de tokens atingido ({total} de {budget}): o modelo não foi "
                f"chamado. Aumente {BUDGET_ENV} ou desligue {BLOCK_ENV}."
            )

    def record_rate_limit(self) -> None:
        with _LOCK:
            data = self._read()
            data["rate_limited_at"] = time.time()
            self._write(data)

    def summary(self) -> dict[str, Any]:
        budget = monthly_budget()
        with _LOCK:
            data = self._read()
        total = data["prompt_tokens"] + data["completion_tokens"]
        percent = _percent(total, budget)
        level = "ok"
        if percent is not None and percent >= WARN_PERCENT:
            level = "over" if percent >= 100 else "warn"
        limited = data["rate_limited_at"]
        if limited is not None and time.time() - limited > RATE_LIMIT_NOTICE_SECONDS:
            limited = None
        return {
            **data,
            "total_tokens": total,
            "budget": budget,
            "percent": percent,
            "level": level,
            "blocking": budget_blocks(),
            "rate_limited_at": limited,
        }
