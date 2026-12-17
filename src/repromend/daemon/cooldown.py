# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


class CooldownStore:
    def __init__(self, db_path: str | Path = ".repromend/state.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        # isolation_level=None: as transações são abertas à mão (BEGIN IMMEDIATE).
        return sqlite3.connect(self.db_path, timeout=30, isolation_level=None)

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS incident_cooldowns (
                    fingerprint TEXT PRIMARY KEY,
                    agent_name TEXT NOT NULL,
                    last_triggered_at TEXT NOT NULL,
                    occurrences INTEGER NOT NULL DEFAULT 1
                )
                """
            )

    def should_process(self, fingerprint: str, agent_name: str, cooldown_minutes: int) -> bool:
        """Decide e registra numa transação só.

        Numa rajada de erros iguais (requisições concorrentes), exatamente um evento passa.
        Antes, cada requisição lia "não visto" antes de qualquer outra gravar, e a rajada
        inteira virava incidentes separados (um ciclo com o modelo e um PR para cada).
        """
        now = datetime.now(UTC)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")  # trava de escrita já na leitura
            try:
                allowed = self._register(conn, fingerprint, agent_name, cooldown_minutes, now)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
            return allowed

    @staticmethod
    def _register(
        conn: sqlite3.Connection,
        fingerprint: str,
        agent_name: str,
        cooldown_minutes: int,
        now: datetime,
    ) -> bool:
        row = conn.execute(
            "SELECT last_triggered_at FROM incident_cooldowns WHERE fingerprint = ?",
            (fingerprint,),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO incident_cooldowns "
                "(fingerprint, agent_name, last_triggered_at, occurrences) VALUES (?, ?, ?, 1)",
                (fingerprint, agent_name, now.isoformat()),
            )
            return True

        if now - datetime.fromisoformat(row[0]) < timedelta(minutes=cooldown_minutes):
            conn.execute(
                "UPDATE incident_cooldowns SET occurrences = occurrences + 1 WHERE fingerprint = ?",
                (fingerprint,),
            )
            return False

        conn.execute(
            "UPDATE incident_cooldowns SET last_triggered_at = ?, occurrences = occurrences + 1 "
            "WHERE fingerprint = ?",
            (now.isoformat(), fingerprint),
        )
        return True

    def list_entries(self, limit: int = 50) -> list[dict[str, Any]]:
        """Fingerprints registrados no cooldown, do mais recente ao mais antigo."""
        bounded = max(1, min(limit, 200))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT fingerprint, agent_name, last_triggered_at, occurrences "
                "FROM incident_cooldowns ORDER BY last_triggered_at DESC LIMIT ?",
                (bounded,),
            ).fetchall()
        return [
            {
                "fingerprint": row[0],
                "agent_name": row[1],
                "last_triggered_at": row[2],
                "occurrences": row[3],
            }
            for row in rows
        ]

    def clear(self, fingerprint: str | None = None) -> int:
        """Remove um fingerprint específico ou limpa todos os cooldowns registrados."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if fingerprint is not None:
                    cur = conn.execute(
                        "DELETE FROM incident_cooldowns WHERE fingerprint = ?",
                        (fingerprint,),
                    )
                else:
                    cur = conn.execute("DELETE FROM incident_cooldowns")
                removed = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
            return removed
