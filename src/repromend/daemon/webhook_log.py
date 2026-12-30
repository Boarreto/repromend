# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""Últimas entregas dos webhooks do GitHub e do Sentry, para o painel mostrar.

Antes, um webhook com o segredo errado ou uma auditoria que falhava só apareciam no log do
daemon: quem configurava não sabia se algo chegou. Aqui ficam as últimas entregas com
assinatura válida e o desfecho de cada uma. As recusadas viram só um contador: qualquer um
que alcance a porta pode mandar uma, e elas empurrariam as entregas de verdade para fora.
"""

import json
import logging
import os
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger("repromend.daemon")

WebhookSource = Literal["github", "sentry"]
SOURCES: tuple[WebhookSource, ...] = ("github", "sentry")
MAX_DELIVERIES = 20
MAX_DETAIL_CHARS = 300


def _now() -> str:
    return datetime.now(UTC).isoformat()


class WebhookLog:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._deliveries = self._read()
        self._rejected: dict[str, dict[str, Any]] = {}

    def _read(self) -> list[dict[str, Any]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, dict) and item.get("source") in SOURCES]

    def _save(self) -> None:
        # O registro é um apoio: sem espaço ou permissão, a entrega segue normalmente.
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._deliveries, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            logger.warning("Não deu para gravar as entregas de webhook: %s", type(exc).__name__)

    def record(
        self,
        source: WebhookSource,
        event: str,
        result: str,
        detail: str = "",
        *,
        event_id: str | None = None,
    ) -> str:
        """Guarda uma entrega com assinatura válida e devolve o id para `update`."""
        delivery: dict[str, Any] = {
            "id": uuid.uuid4().hex,
            "at": _now(),
            "source": source,
            "event": event[:60],
            "result": result,
            "detail": detail[:MAX_DETAIL_CHARS],
        }
        if event_id:
            delivery["event_id"] = event_id[:80]
        with self._lock:
            mine = [item for item in self._deliveries if item["source"] == source]
            others = [item for item in self._deliveries if item["source"] != source]
            self._deliveries = others + mine[-(MAX_DELIVERIES - 1) :] + [delivery]
            self._save()
        return str(delivery["id"])

    def update(self, delivery_id: str, result: str, detail: str = "") -> None:
        with self._lock:
            for item in self._deliveries:
                if item.get("id") == delivery_id:
                    item.update(result=result, detail=detail[:MAX_DETAIL_CHARS])
                    self._save()
                    return

    def mark_interrupted(self) -> int:
        """Ao iniciar: nenhuma entrega que ficou em andamento num daemon anterior ainda roda."""
        changed = 0
        with self._lock:
            for item in self._deliveries:
                if item.get("result") == "queued":
                    # Na 1.1.0, a entrega do Sentry que virava incidente ficava "queued".
                    item["result"] = "incident" if item["source"] == "sentry" else "interrupted"
                    changed += 1
            if changed:
                self._save()
        return changed

    def reject(self, source: WebhookSource) -> None:
        """Conta uma entrega com assinatura ausente ou errada (só em memória)."""
        with self._lock:
            before = self._rejected.get(source, {"count": 0})
            self._rejected[source] = {"count": before["count"] + 1, "at": _now()}

    def view(self, source: WebhookSource) -> dict[str, Any]:
        """As entregas de uma origem, da mais nova para a mais antiga."""
        with self._lock:
            mine = [dict(item) for item in self._deliveries if item["source"] == source]
            return {"deliveries": mine[::-1], "rejected": self._rejected.get(source)}
