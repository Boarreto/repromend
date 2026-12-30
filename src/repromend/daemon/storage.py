# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import json
import logging
import os
import re
import shutil
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from repromend.schemas.events import ErrorEvent

logger = logging.getLogger(__name__)

# event_id vem de fora (POST /events) e vira nome de arquivo: só caracteres seguros.
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_MAX_FILE_CHARS = 200_000
MAX_MEMORY_NOTE_CHARS = 400
MAX_MEMORY_NOTES = 200
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_date_bound(raw: str, *, end_of_day: bool = False) -> datetime:
    """Converte data (`YYYY-MM-DD`) ou ISO-8601 em datetime UTC para filtros de período."""
    text = raw.strip()
    if not text:
        raise ValueError("Data vazia")
    if _DATE_ONLY.fullmatch(text):
        year, month, day = (int(part) for part in text.split("-"))
        if end_of_day:
            return datetime(year, month, day, 23, 59, 59, 999999, tzinfo=UTC)
        return datetime(year, month, day, 0, 0, 0, tzinfo=UTC)
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _event_timestamp(event: dict[str, Any], path: Path) -> datetime:
    raw = event.get("timestamp")
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)


def is_safe_event_id(event_id: str) -> bool:
    return isinstance(event_id, str) and bool(_SAFE_ID.fullmatch(event_id))


def _inside(directory: Path, name: str) -> Path:
    """Caminho de `name` dentro de `directory`, conferido depois de resolver.

    O `event_id` já passou pelo `_SAFE_ID`; esta é a segunda trava, a que vale mesmo se
    um dia o padrão mudar: `..`, caminho absoluto ou barra invertida no Windows não saem
    da pasta.
    """
    base = os.path.realpath(directory)
    full = os.path.realpath(os.path.join(base, name))
    if not full.startswith(base + os.sep):
        raise ValueError(f"Caminho fora de {directory}: {name!r}")
    return Path(full)


class _IgnoredScope(BaseModel):
    total: int = Field(default=0, ge=0)
    files: list[str] = Field(default_factory=list, max_length=5)


class PruneResult(BaseModel):
    removed: list[str]
    # Antigos, mas sem desfecho: ficaram.
    unfinished: list[str]
    failed: list[str]


def _last_activity(paths: list[Path]) -> float:
    """Data da mudança mais recente entre os arquivos e o conteúdo das pastas."""
    newest = 0.0
    for path in paths:
        try:
            inner = [p.stat().st_mtime for p in path.rglob("*")] if path.is_dir() else []
            newest = max(newest, path.stat().st_mtime, *inner)
        except OSError:
            return float("inf")  # mudando agora, ou ilegível: na dúvida, fica
    return newest


def _delete(paths: list[Path]) -> None:
    for path in paths:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)


class EventStore:
    """Persiste eventos recebidos e resultados de healing para auditoria e `repromend replay`."""

    def __init__(self, state_dir: str | Path = ".repromend", *, create_dirs: bool = True) -> None:
        self.state_dir = Path(state_dir)
        self.events_dir = self.state_dir / "events"
        self.outcomes_dir = self.state_dir / "outcomes"
        self.progress_dir = self.state_dir / "progress"
        self.llm_dir = self.state_dir / "llm"
        self.drafts_dir = self.state_dir / "pr_drafts"
        self.memory_dir = self.state_dir / "memory"
        self.proactive_dir = self.state_dir / "proactive"
        if create_dirs:
            self.events_dir.mkdir(parents=True, exist_ok=True)
            self.outcomes_dir.mkdir(parents=True, exist_ok=True)
            self.progress_dir.mkdir(parents=True, exist_ok=True)
        self._ignored_lock = threading.Lock()
        self._ignored_path = self.state_dir / "ignored_scope.json"
        try:
            self._ignored = _IgnoredScope.model_validate_json(self._ignored_path.read_bytes())
        except (OSError, ValidationError):
            self._ignored = _IgnoredScope()

    def record_ignored_scope(self, filename: str) -> None:
        """Guarda só o total e os cinco nomes distintos mais recentes, já sanitizados."""
        with self._ignored_lock:
            files = [filename, *(f for f in self._ignored.files if f != filename)]
            updated = _IgnoredScope(total=self._ignored.total + 1, files=files[:5])
            self._ignored = updated
            tmp = self._ignored_path.with_suffix(".tmp")
            try:
                tmp.write_text(updated.model_dump_json(), encoding="utf-8")
                os.replace(tmp, self._ignored_path)
            except OSError as exc:
                # A próxima gravação leva também as contagens que só ficaram na memória.
                logger.warning(
                    "Não foi possível gravar ignored_scope.json: %s; contador mantido em memória",
                    type(exc).__name__,
                )

    def clear_ignored_scope(self) -> None:
        with self._ignored_lock:
            self._ignored_path.unlink(missing_ok=True)
            self._ignored = _IgnoredScope()

    def ignored_scope(self) -> dict[str, Any]:
        with self._ignored_lock:
            return self._ignored.model_dump()

    def _path(self, directory: Path, event_id: str, suffix: str = "") -> Path:
        """Arquivo de um incidente. Todo `event_id` vira caminho só por aqui."""
        if not is_safe_event_id(event_id):
            raise ValueError(f"event_id inválido: {event_id!r}")
        return _inside(directory, f"{event_id}{suffix}")

    def _path_or_none(self, directory: Path, event_id: str, suffix: str = "") -> Path | None:
        try:
            return self._path(directory, event_id, suffix)
        except ValueError:
            return None

    def has_event(self, event_id: str) -> bool:
        path = self._path_or_none(self.events_dir, event_id, ".json")
        return path is not None and path.is_file()

    def save_event(self, event: ErrorEvent) -> Path:
        target = self._path(self.events_dir, event.event_id, ".json")
        # Antes de criar o arquivo: um evento que não serializa não deixa um vazio no disco.
        text = event.model_dump_json(indent=2)
        # Criação exclusiva ("x"): o `has_event` da rota é só um atalho; dois POSTs com o
        # mesmo event_id ao mesmo tempo passavam os dois por ele e o segundo sobrescrevia
        # o primeiro (ler antes de travar). Aqui só um consegue; o outro recebe
        # FileExistsError.
        with target.open("x", encoding="utf-8") as fh:
            fh.write(text)
        return target

    def load_event(self, event_id: str) -> ErrorEvent:
        """Carrega um evento guardado. Um id vindo de fora nunca é lido como caminho do disco."""
        path = self._path(self.events_dir, event_id, ".json")
        return ErrorEvent.model_validate_json(path.read_text(encoding="utf-8"))

    def save_outcome(
        self,
        event_id: str,
        agent_name: str | None,
        outcome: BaseModel,
        pr_info: BaseModel | None = None,
    ) -> Path:
        payload: dict[str, Any] = {
            "event_id": event_id,
            "agent_name": agent_name,
            "outcome": outcome.model_dump(mode="json"),
            "pr": pr_info.model_dump(mode="json") if pr_info is not None else None,
        }
        target = self._path(self.outcomes_dir, event_id, ".json")
        target.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return target

    def list_recent_outcomes(self, limit: int = 20) -> list[dict[str, Any]]:
        files = sorted(
            self.outcomes_dir.glob("*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:limit]
        results: list[dict[str, Any]] = []
        for file_path in files:
            try:
                results.append(json.loads(file_path.read_text(encoding="utf-8")))
            except json.JSONDecodeError:
                continue
        return results

    # --- Retenção ---

    def _incident_files(self, event_id: str) -> list[Path]:
        """Tudo o que um incidente deixou no disco. O evento vem por último: se algo falhar
        no meio, o incidente continua na lista e a próxima limpeza termina o serviço."""
        candidates = [
            self._path(self.llm_dir, event_id),
            _inside(self.drafts_dir, f"pr_{event_id}.md"),
            self._path(self.progress_dir, event_id, ".jsonl"),
            self._path(self.outcomes_dir, event_id, ".json"),
            self._path(self.events_dir, event_id, ".json"),
        ]
        return [path for path in candidates if path.exists()]

    def delete_incident(self, event_id: str) -> None:
        """Apaga o incidente inteiro. A memória do agente e as configurações ficam."""
        _delete(self._incident_files(event_id))

    def prune(
        self, older_than: timedelta, *, dry_run: bool = False, now: datetime | None = None
    ) -> "PruneResult":
        """Apaga incidentes e auditorias de PR sem atividade há mais de `older_than`.

        Incidente sem desfecho nunca é apagado: pode estar rodando ou esperando uma resposta
        no modo manual.
        """
        cutoff = ((now or datetime.now(UTC)) - older_than).timestamp()
        pending = set(self.pending_event_ids())
        removed: list[str] = []
        unfinished: list[str] = []
        failed: list[str] = []

        def drop(label: str, paths: list[Path]) -> None:
            try:
                if not dry_run:
                    _delete(paths)
            except OSError as exc:
                logger.warning("Não foi possível apagar %s: %s", label, type(exc).__name__)
                failed.append(label)
            else:
                removed.append(label)

        for event_file in sorted(self.events_dir.glob("*.json")):
            event_id = event_file.stem
            if not is_safe_event_id(event_id):
                continue
            paths = self._incident_files(event_id)
            if _last_activity(paths) >= cutoff:
                continue
            if event_id in pending:
                unfinished.append(event_id)
                continue
            drop(event_id, paths)

        # Auditorias de PR: relatório, conversa com o modelo e rascunho do comentário.
        audits = [
            *self.proactive_dir.glob("*.json"),
            *self.llm_dir.glob("proactive-*"),
            *self.drafts_dir.glob("proactive_*.md"),
        ]
        for path in sorted(audits):
            if not path.is_symlink() and _last_activity([path]) < cutoff:
                drop(f"{path.parent.name}/{path.name}", [path])
        return PruneResult(removed=removed, unfinished=unfinished, failed=failed)

    # --- Linha do tempo do incidente (painel /ui) ---

    def append_progress(self, event_id: str, step: str, data: dict[str, Any] | None = None) -> None:
        """Acrescenta um passo à linha do tempo (`progress/<event_id>.jsonl`, só INSERT)."""
        path = self._path_or_none(self.progress_dir, event_id, ".jsonl")
        if path is None:
            return
        entry = {"at": datetime.now(UTC).isoformat(), "step": step, **(data or {})}
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")

    def read_progress(self, event_id: str) -> list[dict[str, Any]]:
        path = self._path_or_none(self.progress_dir, event_id, ".jsonl")
        if path is None or not path.is_file():
            return []
        entries: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return entries

    def event_mtime(self, event_id: str) -> float:
        return self._path(self.events_dir, event_id, ".json").stat().st_mtime

    def pending_event_ids(self) -> list[str]:
        """Incidentes aceitos que não terminaram (sem desfecho nem erro), por ordem de chegada.

        A fila de ciclos vive na memória do daemon: depois de um reinício, são estes que
        ficaram pela metade ou nem começaram.
        """
        pending: list[tuple[float, str]] = []
        for path in self.events_dir.glob("*.json"):
            event_id = path.stem
            outcome = self._path_or_none(self.outcomes_dir, event_id, ".json")
            if outcome is None or outcome.is_file():
                continue
            progress = self.read_progress(event_id)
            if progress and progress[-1].get("step") == "error":
                continue
            pending.append((path.stat().st_mtime, event_id))
        return [event_id for _, event_id in sorted(pending)]

    def _read_json(self, path: Path) -> dict[str, Any] | None:
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return loaded if isinstance(loaded, dict) else None

    def count_by_status(self) -> dict[str, int]:
        """Conta todos os incidentes armazenados por status, sem ler payloads privados."""
        counts: dict[str, int] = {}
        for event_path in self.events_dir.glob("*.json"):
            event_id = event_path.stem
            if not is_safe_event_id(event_id):
                continue
            outcome_path = self._path_or_none(self.outcomes_dir, event_id, ".json")
            outcome = (
                self._read_json(outcome_path)
                if outcome_path is not None and outcome_path.is_file()
                else None
            )
            progress = [] if outcome is not None else self.read_progress(event_id)
            status = _status_of(progress, outcome)
            counts[status] = counts.get(status, 0) + 1
        return dict(sorted(counts.items()))

    def list_incidents(
        self,
        limit: int = 50,
        *,
        offset: int = 0,
        since: datetime | None = None,
        until: datetime | None = None,
        query: str | None = None,
        agent: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """Incidentes recebidos, do mais novo ao mais antigo, com filtros opcionais.

        Os filtros rodam antes de `offset` e `limit` (docs/LICOES.md): incidentes recentes fora
        do filtro não escondem ocorrências anteriores que casam com a busca.
        """
        files = sorted(
            self.events_dir.glob("*.json"),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
        needle = query.strip().lower() if query and query.strip() else None
        wanted_agent = agent.strip() if agent and agent.strip() else None
        wanted_status = status.strip() if status and status.strip() else None
        incidents: list[dict[str, Any]] = []
        for path in files:
            if len(incidents) >= limit:
                break
            event = self._read_json(path)
            if event is None:
                continue
            if since is not None or until is not None:
                ts = _event_timestamp(event, path)
                if since is not None and ts < since:
                    continue
                if until is not None and ts > until:
                    continue
            event_id = str(event.get("event_id", path.stem))
            outcome_path = self._path_or_none(self.outcomes_dir, event_id, ".json")
            if outcome_path is None:
                continue
            progress = self.read_progress(event_id)
            outcome = self._read_json(outcome_path)
            agent_name = next((p["agent"] for p in progress if p.get("step") == "received"), None)
            inc_status = _status_of(progress, outcome)
            if wanted_agent is not None and (agent_name or "sem agente") != wanted_agent:
                continue
            if wanted_status is not None and inc_status != wanted_status:
                continue
            if needle is not None:
                haystack = " ".join(
                    str(part)
                    for part in (
                        event_id,
                        event.get("exception_type") or "",
                        event.get("exception_message") or "",
                        event.get("culprit_file") or "",
                        event.get("culprit_function") or "",
                        agent_name or "",
                    )
                ).lower()
                if needle not in haystack:
                    continue
            if offset > 0:
                offset -= 1
                continue
            incidents.append(
                {
                    "event_id": event_id,
                    "timestamp": event.get("timestamp"),
                    "exception_type": event.get("exception_type"),
                    "exception_message": event.get("exception_message"),
                    "culprit_file": event.get("culprit_file"),
                    "culprit_function": event.get("culprit_function"),
                    "agent": agent_name,
                    "status": inc_status,
                    "last_step": progress[-1]["step"] if progress else None,
                    "updated_at": progress[-1]["at"] if progress else event.get("timestamp"),
                }
            )
        return incidents

    def read_agent_memory(self, agent_name: str) -> list[str]:
        """Invariantes aprendidos pelo agente em `memory/<agente>.md` (somente leitura)."""
        if not self.memory_dir.is_dir():
            return []
        try:
            path = _inside(self.memory_dir, f"{agent_name}.md")
        except ValueError:
            return []
        if not path.is_file():
            return []
        notes: list[str] = []
        for raw_line in _read_text(path).splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("- "):
                line = line[2:].strip()
            if line:
                notes.append(line)
        return notes

    def add_agent_memory(self, agent_name: str, note: str) -> list[str]:
        """Acrescenta um invariante curto (uma linha) à memória do agente."""
        cleaned = _CONTROL_CHARS.sub(" ", note)
        flat = " ".join(cleaned.split())
        if not flat:
            raise ValueError("O invariante não pode ficar vazio.")
        if len(flat) > MAX_MEMORY_NOTE_CHARS:
            raise ValueError(f"Limite de {MAX_MEMORY_NOTE_CHARS} caracteres por invariante.")
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        path = _inside(self.memory_dir, f"{agent_name}.md")
        existing = self.read_agent_memory(agent_name)
        if len(existing) >= MAX_MEMORY_NOTES:
            raise ValueError(
                f"Limite de {MAX_MEMORY_NOTES} invariantes atingido; remova algum antes."
            )
        existing.append(flat)
        self._write_memory_lines(path, existing)
        return existing

    def delete_agent_memory(self, agent_name: str, index: int) -> list[str]:
        """Remove o invariante na posição `index` da memória do agente."""
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        path = _inside(self.memory_dir, f"{agent_name}.md")
        existing = self.read_agent_memory(agent_name)
        if index < 0 or index >= len(existing):
            raise IndexError("Invariante não encontrado.")
        existing.pop(index)
        self._write_memory_lines(path, existing)
        return existing

    @staticmethod
    def _write_memory_lines(path: Path, notes: list[str]) -> None:
        tmp = path.with_suffix(".tmp")
        text = "".join(f"- {item}\n" for item in notes)
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)

    def submit_manual_response(self, event_id: str, raw_json: str) -> str:
        """Grava atomicamente a resposta JSON do pedido manual pendente de `event_id`.

        Valida que o conteúdo é um objeto JSON válido antes de tocar no disco; o
        `ManualLLMExchange` valida o schema Pydantic logo em seguida e segue o ciclo.
        """
        if len(raw_json) > _MAX_FILE_CHARS:
            raise ValueError("Resposta JSON grande demais.")
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"JSON inválido: {exc.msg} (linha {exc.lineno}).") from None
        if not isinstance(parsed, dict):
            raise ValueError("A resposta deve ser um objeto JSON ({...}).")

        exchange_dir = self._path(self.llm_dir, event_id)
        if not exchange_dir.is_dir():
            raise LookupError("Este incidente não tem pedido manual aguardando resposta.")
        pending = [
            prompt.name.removesuffix(".prompt.md")
            for prompt in sorted(exchange_dir.glob("*.prompt.md"))
            if not (exchange_dir / (prompt.name[:-10] + ".response.json")).is_file()
        ]
        if not pending:
            raise LookupError("Este incidente não está aguardando resposta manual.")
        stem = pending[-1]
        target = _inside(exchange_dir, f"{stem}.response.json")
        tmp = _inside(exchange_dir, f"{stem}.response.tmp")
        tmp.write_text(json.dumps(parsed, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, target)
        return stem

    def list_proactive_reports(self, limit: int = 20) -> list[dict[str, Any]]:
        """Relatórios de auditoria proativa de PRs salvos em `proactive/`, mais novos antes."""
        if not self.proactive_dir.is_dir():
            return []
        files = sorted(
            self.proactive_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True
        )
        reports: list[dict[str, Any]] = []
        for path in files:
            if len(reports) >= limit:
                break
            data = self._read_json(path)
            if data is None:
                continue
            updated = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat()
            reports.append({"id": path.stem, "updated_at": updated, **data})
        return reports

    def proactive_report_detail(self, report_id: str) -> dict[str, Any] | None:
        """Lê um relatório proativo específico por id seguro (sem traversal)."""
        if not self.proactive_dir.is_dir() or not is_safe_event_id(report_id):
            return None
        try:
            path = _inside(self.proactive_dir, f"{report_id}.json")
        except ValueError:
            return None
        if not path.is_file():
            return None
        data = self._read_json(path)
        if data is None:
            return None
        updated = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat()
        return {"id": report_id, "updated_at": updated, **data}

    def is_running(self, event_id: str) -> bool:
        """O incidente ainda está na fila ou no meio do ciclo (sem desfecho e sem erro)."""
        outcome_path = self._path_or_none(self.outcomes_dir, event_id, ".json")
        if outcome_path is None:
            return False
        progress = self.read_progress(event_id)
        outcome = self._read_json(outcome_path)
        return _status_of(progress, outcome) in {"received", "queued", "running", "waiting_llm"}

    def start_replay(self, event_id: str) -> None:
        """Prepara o incidente para rodar o ciclo de novo.

        O desfecho e as trocas com o LLM da rodada anterior vão para `replaced/`: o status
        volta a ser calculado pela linha do tempo, e o modo manual não reaproveita uma
        resposta antiga como se fosse da rodada nova. A linha do tempo fica inteira, com
        o passo `replay` separando as rodadas.
        """
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
        outcome = self._path(self.outcomes_dir, event_id, ".json")
        if outcome.is_file():
            target = self.outcomes_dir / "replaced"
            target.mkdir(exist_ok=True)
            outcome.replace(self._path(target, event_id, f"-{stamp}.json"))
        exchanges = self._path(self.llm_dir, event_id)
        if exchanges.is_dir():
            target = self.llm_dir / "replaced"
            target.mkdir(parents=True, exist_ok=True)
            exchanges.replace(self._path(target, event_id, f"-{stamp}"))
        self.append_progress(event_id, "replay", {})

    def incident_detail(self, event_id: str) -> dict[str, Any] | None:
        """Tudo de um incidente: evento, linha do tempo, trocas com o LLM, resultado e PR."""
        event_path = self._path_or_none(self.events_dir, event_id, ".json")
        if event_path is None:
            return None
        event = self._read_json(event_path)
        if event is None:
            return None
        progress = self.read_progress(event_id)
        outcome = self._read_json(self._path(self.outcomes_dir, event_id, ".json"))
        draft_path = _inside(self.drafts_dir, f"pr_{event_id}.md")
        return {
            "event": event,
            "status": _status_of(progress, outcome),
            "progress": progress,
            "llm": self._llm_exchanges(event_id),
            "outcome": outcome,
            "pr_draft": _read_text(draft_path) if draft_path.is_file() else None,
        }

    def _llm_exchanges(self, event_id: str) -> list[dict[str, Any]]:
        exchange_dir = self._path(self.llm_dir, event_id)
        if not exchange_dir.is_dir():
            return []
        exchanges: list[dict[str, Any]] = []
        for prompt in sorted(exchange_dir.glob("*.prompt.md")):
            stem = prompt.name.removesuffix(".prompt.md")
            response = exchange_dir / f"{stem}.response.json"
            error = exchange_dir / f"{stem}.error.txt"
            exchanges.append(
                {
                    "name": stem,
                    "prompt_file": str(prompt.resolve()),
                    "response_file": str(response.resolve()),
                    "prompt": _read_text(prompt),
                    "response": _read_text(response) if response.is_file() else None,
                    "error": _read_text(error) if error.is_file() else None,
                    "rejected": len(list(exchange_dir.glob(f"{stem}.response.rejected-*.json"))),
                }
            )
        return exchanges


def load_event_file(path: Path) -> ErrorEvent:
    """Carrega um evento de um arquivo qualquer do disco.

    Só para a linha de comando (`repromend replay`), em que o caminho é de quem roda o
    comando. As rotas da API usam `EventStore.load_event`, que só aceita `event_id`.
    """
    return ErrorEvent.model_validate_json(path.read_text(encoding="utf-8"))


def _read_text(path: Path) -> str:
    text = path.read_text(encoding="utf-8", errors="replace")
    return text if len(text) <= _MAX_FILE_CHARS else text[:_MAX_FILE_CHARS] + "\n[...]"


# Statuses inferred from persisted progress, rather than from a healing outcome.
_RECEIVED_STATUS = "received"
_DEFAULT_PROGRESS_STATUS = "running"
_DEFAULT_OUTCOME_STATUS = "done"
_PROGRESS_STATUS_BY_STEP = {
    "error": "error",
    "llm_request": "waiting_llm",
    "queued": "queued",
}
INFERRED_INCIDENT_STATUSES = (
    _RECEIVED_STATUS,
    _DEFAULT_PROGRESS_STATUS,
    _DEFAULT_OUTCOME_STATUS,
    *_PROGRESS_STATUS_BY_STEP.values(),
)


def _status_of(progress: list[dict[str, Any]], outcome: dict[str, Any] | None) -> str:
    if outcome is not None:
        return str(outcome.get("outcome", {}).get("status", _DEFAULT_OUTCOME_STATUS))
    if not progress:
        return _RECEIVED_STATUS
    last = progress[-1].get("step")
    if isinstance(last, str):
        return _PROGRESS_STATUS_BY_STEP.get(last, _DEFAULT_PROGRESS_STATUS)
    return _DEFAULT_PROGRESS_STATUS
