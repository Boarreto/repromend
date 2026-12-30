# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import hashlib
import hmac
import json
import logging
import os
import secrets
import subprocess
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel

from repromend import __version__
from repromend.daemon import alerts, autostart, desktop
from repromend.daemon.alerts import build_alert, notify
from repromend.daemon.auth import (
    configured_token,
    is_loopback_host,
    require_access,
    require_panel_request,
    token_problem,
)
from repromend.daemon.autostart import AUTOSTARTED_ENV
from repromend.daemon.cooldown import CooldownStore
from repromend.daemon.git_repo import validate_git_ref
from repromend.daemon.ingest import (
    MalformedPayloadError,
    SentryAdapter,
    verify_sentry_signature,
)
from repromend.daemon.orchestrator.loop import HealingOrchestrator, HealingOutcome
from repromend.daemon.orchestrator.manual_llm import is_manual_model
from repromend.daemon.patch_diff import patch_diff, unified_patch
from repromend.daemon.preflight import SCOPE_ERRORS, repo_problem
from repromend.daemon.proactive import auditor as proactive_auditor
from repromend.daemon.proactive.diff import collect_changesets
from repromend.daemon.sandbox.runner import SANDBOX_LABEL, SandboxRunner, remove_orphans
from repromend.daemon.scope.ast_mapper import build_scope_context, match_agent_for_file
from repromend.daemon.security_checks import run_security_checks
from repromend.daemon.settings import FIELDS as SETTINGS_FIELDS
from repromend.daemon.settings import SettingsStore
from repromend.daemon.simulator import simulate_incident
from repromend.daemon.state_dir import protect_state_dir, state_problem
from repromend.daemon.storage import EventStore, is_safe_event_id, parse_date_bound
from repromend.daemon.token_usage import TokenUsageStore
from repromend.daemon.triage import external_fingerprint, triage_event
from repromend.daemon.vcs.github_pr import GitHubPRCreator, PRResult
from repromend.daemon.vcs.pr_commenter import post_report
from repromend.daemon.webhook_log import WebhookLog
from repromend.schemas.config import (
    AgentScopeConfig,
    SandboxConfig,
    load_scope_config,
)
from repromend.schemas.events import ErrorEvent, ExternalDiagnosis
from repromend.sdk.sanitizer import (
    mask_personal_data,
    mask_personal_values,
    redact_body,
    redact_message,
    redact_secret_patterns,
    redact_value,
    strip_url_secrets,
)

logger = logging.getLogger("repromend.daemon")

REPO_PATH = Path(os.getenv("REPROMEND_REPO_PATH", "/workspace/repo")).resolve()
SCOPE_FILE = Path(os.getenv("REPROMEND_SCOPE_FILE", str(REPO_PATH / "agent-scope.yaml")))
STATE_DIR = Path(os.getenv("REPROMEND_STATE_DIR", ".repromend"))
LLM_TIMEOUT_SECONDS = float(os.getenv("REPROMEND_LLM_TIMEOUT_SECONDS", "300"))
LLM_RETRIES = int(os.getenv("REPROMEND_LLM_RETRIES", "3"))
LLM_RETRY_WAIT_SECONDS = float(os.getenv("REPROMEND_LLM_RETRY_WAIT_SECONDS", "10"))

_TOKEN_PROBLEM = token_problem(configured_token())
if _TOKEN_PROBLEM:
    raise RuntimeError(_TOKEN_PROBLEM)

# Recebem eventos (custam LLM e containers) ou expõem código e stack traces.
PROTECTED = [Depends(require_access)]
# Ações do painel: além do acesso, o cabeçalho do painel (anti-CSRF).
PANEL_ACTION = [Depends(require_access), Depends(require_panel_request)]
# Dois cliques em "Rodar de novo" ao mesmo tempo não podem iniciar dois ciclos.
_replay_lock = threading.Lock()

# Retomar no início os incidentes que um reinício deixou pela metade (a fila é em memória).
RESUME_ON_START = os.getenv("REPROMEND_RESUME_ON_START", "true").lower() != "false"
# Incidente mais velho que isso não é retomado (o código e o banco já mudaram; e um
# incidente preso de uma versão antiga não deve disparar um ciclo com o modelo).
RESUME_MAX_AGE_HOURS = float(os.getenv("REPROMEND_RESUME_MAX_AGE_HOURS", "24"))
# Retomadas por incidente: se o daemon cai sempre no mesmo ciclo, para de tentar.
MAX_RESUMES = 2
# Dona dos containers da sandbox deste daemon (uma por pasta de estado).
SANDBOX_INSTANCE = "daemon-" + hashlib.sha256(str(STATE_DIR.resolve()).encode()).hexdigest()[:12]


# Sem a variável (ou com 0), nada é apagado.
RETENTION_ENV = "REPROMEND_RETENTION_DAYS"
RETENTION_INTERVAL_SECONDS = 24 * 3600


def _retention_days() -> int:
    raw = (os.getenv(RETENTION_ENV) or "").strip()
    if not raw:
        return 0
    if not raw.isdecimal() or len(raw) > 5:
        logger.warning("%s inválido: use dias inteiros. Nada será apagado.", RETENTION_ENV)
        return 0
    return int(raw)


def _prune_loop(days: int, stop: threading.Event) -> None:
    """Limpa ao iniciar e uma vez por dia: o daemon costuma ficar meses no ar."""
    while True:
        try:
            result = event_store.prune(timedelta(days=days))
            if result.removed:
                logger.info("Retenção de %s dias: %s apagado(s)", days, len(result.removed))
        except Exception as exc:
            logger.warning("A limpeza de incidentes antigos falhou: %s", type(exc).__name__)
        if stop.wait(RETENTION_INTERVAL_SECONDS):
            return


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Antes de aceitar eventos: depois, a limpeza poderia derrubar a sandbox de um ciclo novo.
    _remove_sandbox_leftovers()
    webhook_log.mark_interrupted()
    if RESUME_ON_START:
        threading.Thread(target=resume_pending_jobs, name="repromend-resume", daemon=True).start()
    stop_pruning = threading.Event()
    days = _retention_days()
    if days:
        threading.Thread(
            target=_prune_loop, args=(days, stop_pruning), name="repromend-prune", daemon=True
        ).start()
    yield
    stop_pruning.set()


# Sem /docs, /redoc e /openapi.json: respondiam sem token, com o mapa de todas as rotas, e a
# página carregava JavaScript de um CDN na mesma origem do painel.
app = FastAPI(
    title="ReproMend Daemon",
    version=__version__,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
protect_state_dir(STATE_DIR)
cooldown_store = CooldownStore(STATE_DIR / "state.db")
event_store = EventStore(STATE_DIR)
# Modelo, GitHub e alertas: o que o painel salvou vence o ambiente (ver settings.py).
settings = SettingsStore(STATE_DIR / "settings.json")
alerts.use_lookup(settings.lookup_env)
desktop.use_lookup(settings.lookup_env)
webhook_log = WebhookLog(STATE_DIR / "webhooks.json")
STARTED_AT = time.time()

UI_PAGE = Path(__file__).parent / "ui" / "index.html"
# Um alerta por serviço externo a cada N minutos (quando o erro não cai em nenhum agente).
EXTERNAL_COOLDOWN_MINUTES = 20
# Tamanho máximo de um evento: o SDK manda bem menos (corpo da requisição limitado a 16 KB).
MAX_EVENT_BYTES = 1_000_000
# Ciclos de correção ao mesmo tempo (cada um sobe containers e chama o modelo); os demais
# esperam na fila. Falhas externas não entram aqui: não usam sandbox nem modelo.
MAX_CONCURRENT_JOBS = max(1, int(os.getenv("REPROMEND_MAX_CONCURRENT_JOBS", "1")))
_job_slots = threading.BoundedSemaphore(MAX_CONCURRENT_JOBS)
_jobs_lock = threading.Lock()
_jobs = {"running": 0, "waiting": 0}


def _count_job(state: str, delta: int) -> None:
    with _jobs_lock:
        _jobs[state] += delta


# Leem o próprio corpo aos poucos, com o próprio teto (_read_webhook_body).
_OWN_BODY_LIMIT = frozenset({"/webhooks/github", "/ingest/sentry"})


def _body_problem(request: Request) -> JSONResponse | None:
    """Recusa o corpo grande antes de ler. O FastAPI lê o corpo inteiro antes de conferir o
    token: sem este teto, qualquer um que alcance a porta enchia a memória do daemon."""
    if request.url.path in _OWN_BODY_LIMIT:
        return None
    is_event = request.method == "POST" and request.url.path == "/events"
    length = request.headers.get("content-length")
    if length is None and not is_event and "transfer-encoding" not in request.headers:
        return None
    if length is None or not length.isdigit():
        return JSONResponse({"detail": "Content-Length obrigatório."}, status_code=411)
    if int(length) > MAX_EVENT_BYTES:
        detail = "Evento grande demais." if is_event else "Corpo da requisição grande demais."
        return JSONResponse({"detail": detail}, status_code=413)
    return None


@app.middleware("http")
async def limit_body_size(request: Request, call_next: Any) -> Response:
    problem = _body_problem(request)
    if problem is not None:
        return problem
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    path = request.url.path
    if path.startswith("/api/") or path == "/incidents":
        response.headers.setdefault("Cache-Control", "no-store")
    elif path == "/ui":
        response.headers.setdefault("Cache-Control", "no-store")
    return response


# Ligado junto com o computador, o daemon costuma ficar pronto antes do Docker Desktop.
DOCKER_START_WAIT_SECONDS = 300
DOCKER_POLL_SECONDS = 5


def _wait_for_docker() -> None:
    """No início automático, espera o Docker subir em vez de perder os primeiros ciclos."""
    if os.getenv(AUTOSTARTED_ENV) != "1":
        return
    deadline = STARTED_AT + DOCKER_START_WAIT_SECONDS
    while time.time() < deadline and not _docker_status()["ok"]:
        time.sleep(DOCKER_POLL_SECONDS)


def _run_healing_job(event: ErrorEvent) -> None:
    def progress(step: str, data: dict[str, Any]) -> None:
        event_store.append_progress(event.event_id, step, data)

    desktop.notify_started(
        event.event_id, event.exception_type, f"{event.culprit_file}:{event.culprit_function}"
    )
    try:
        if not _job_slots.acquire(blocking=False):
            progress("queued", {"running": MAX_CONCURRENT_JOBS})
            _count_job("waiting", 1)
            try:
                _job_slots.acquire()
            finally:
                _count_job("waiting", -1)
        _count_job("running", 1)
        try:
            _wait_for_docker()
            _heal(event, progress)
        finally:
            _count_job("running", -1)
            _job_slots.release()
    except Exception as exc:
        # Sem isso a falha some no log do BackgroundTasks e o painel fica "em andamento".
        detail = _scrub(f"{type(exc).__name__}: {exc}", max_chars=800)
        logger.error("Incidente %s falhou: %s", event.event_id, detail)
        progress("error", {"message": detail})
        notify(build_alert(event, "error", error=detail), progress)


def _run_external_job(event: ErrorEvent, diagnosis: ExternalDiagnosis, agent: str | None) -> None:
    """Falha de terceiros: registra o diagnóstico e avisa, sem LLM, sandbox nem PR."""

    def progress(step: str, data: dict[str, Any]) -> None:
        event_store.append_progress(event.event_id, step, data)

    progress("triage", diagnosis.model_dump(mode="json"))
    outcome = HealingOutcome(status="external", iterations_used=0, external=diagnosis)
    event_store.save_outcome(event.event_id, agent, outcome)
    logger.info(
        "Incidente %s é externo (%s): %s", event.event_id, diagnosis.service, diagnosis.rule
    )
    notify(build_alert(event, "external", agent_name=agent, diagnosis=diagnosis), progress)


def _remove_sandbox_leftovers() -> None:
    try:
        removed = remove_orphans(SANDBOX_INSTANCE)
    except Exception:
        logger.warning("Não deu para limpar a sandbox de antes do reinício", exc_info=True)
        return
    if removed:
        logger.info("Removidos %s containers/redes da sandbox de antes do reinício", removed)


def resume_pending_jobs() -> list[str]:
    """Reprocessa, em ordem de chegada, os incidentes sem desfecho de antes do reinício.

    Fica de fora (com um erro na linha do tempo) o incidente velho demais ou que já foi
    retomado MAX_RESUMES vezes sem terminar.
    """
    resumed: list[str] = []
    cutoff = time.time() - RESUME_MAX_AGE_HOURS * 3600
    for event_id in event_store.pending_event_ids():
        progress = event_store.read_progress(event_id)
        attempts = sum(1 for entry in progress if entry.get("step") == "resumed")
        if attempts >= MAX_RESUMES:
            reason = f"não retomado: o ciclo já foi interrompido {attempts + 1} vezes"
        elif event_store.event_mtime(event_id) < cutoff:
            reason = f"não retomado: incidente com mais de {RESUME_MAX_AGE_HOURS:g} h"
        else:
            reason = None
        if reason is not None:
            event_store.append_progress(event_id, "error", {"message": reason})
            continue
        event_store.append_progress(event_id, "resumed", {"reason": "daemon reiniciado"})
        try:
            event = event_store.load_event(event_id)
        except Exception as exc:
            event_store.append_progress(
                event_id, "error", {"message": _scrub(f"evento ilegível: {exc}")}
            )
            continue
        resumed.append(event_id)
        _dispatch(event)
    if resumed:
        logger.info("Retomados %s incidente(s) de antes do reinício", len(resumed))
    resume_pending_audits()
    return resumed


def resume_pending_audits() -> list[str]:
    """Reexecuta, no máximo uma vez, auditorias de PR interrompidas antes do reinício."""
    resumed: list[str] = []
    for delivery_id, audit in webhook_log.resumable_audits(max_age_hours=RESUME_MAX_AGE_HOURS):
        try:
            validate_git_ref(audit["base_sha"], "base_sha")
            validate_git_ref(audit["head_sha"], "head_sha")
        except ValueError as exc:
            webhook_log.update(
                delivery_id, "error", _scrub(f"PR #{audit['pr_number']}: {exc}", max_chars=300)
            )
            continue
        if _run_proactive_job(
            base_sha=audit["base_sha"],
            head_sha=audit["head_sha"],
            pr_number=audit["pr_number"],
            repo_full_name=audit["repo_full_name"],
            title=audit["title"],
            delivery_id=delivery_id,
            resumed=True,
        ):
            resumed.append(delivery_id)
    if resumed:
        logger.info("Retomadas %s auditoria(s) de PR de antes do reinício", len(resumed))
    return resumed


def _dispatch(event: ErrorEvent) -> None:
    """Roda o ciclo de um evento já aceito (cooldown já passou): externo ou correção."""
    try:
        config = load_scope_config(SCOPE_FILE)
        diagnosis = triage_event(event, config)
        agent = match_agent_for_file(event.culprit_file, config)
    except Exception as exc:
        event_store.append_progress(
            event.event_id, "error", {"message": _scrub(str(exc), max_chars=800)}
        )
        return
    if diagnosis is not None:
        _run_external_job(event, diagnosis, agent.name if agent else None)
    else:
        _run_healing_job(event)


def _open_pr(
    agent: AgentScopeConfig, event: ErrorEvent, outcome: HealingOutcome, sandbox: SandboxConfig
) -> PRResult:
    """Abre o PR; se o GitHub falhar, guarda o rascunho em vez de perder a correção.

    Antes, uma falha aqui (GitHub fora do ar, token sem permissão) virava erro no ciclo
    inteiro: a correção já validada na sandbox não era salva em lugar nenhum.
    """
    drafts_dir = STATE_DIR / "pr_drafts"
    creator = GitHubPRCreator(
        token=settings.get("github_token") or "",
        repo_full_name=settings.get("github_repo") or "",
        base_branch=settings.get("github_base_branch"),
        dry_run=settings.get_bool("pr_dry_run"),
        drafts_dir=drafts_dir,
    )
    try:
        return creator.create_fix_pr(agent.name, event, outcome, agent=agent, sandbox=sandbox)
    except Exception as exc:
        logger.warning("PR do incidente %s não foi aberto: %s", event.event_id, _scrub(repr(exc)))
        draft = GitHubPRCreator(dry_run=True, drafts_dir=drafts_dir).create_fix_pr(
            agent.name, event, outcome, agent=agent, sandbox=sandbox
        )
        draft.message = (
            f"O PR não foi aberto ({type(exc).__name__}). Rascunho salvo em "
            f"{draft.draft_path}; abra o PR à mão ou rode o replay depois."
        )
        return draft


def _heal(event: ErrorEvent, progress: Any) -> None:
    config = load_scope_config(SCOPE_FILE)
    agent = match_agent_for_file(event.culprit_file, config)
    if agent is None:
        # O agent-scope.yaml mudou entre a chegada e o processamento.
        raise RuntimeError(f"Nenhum agente cuida mais de {event.culprit_file}")

    context = build_scope_context(
        REPO_PATH, agent, event.culprit_file, STATE_DIR, commit_sha=event.commit_sha
    )
    progress(
        "context_built",
        {
            "scope_files": sorted(context.scope_files),
            "read_only": sorted(context.read_only_signatures),
            "has_memory": bool(context.module_memory),
            "model": settings.get("llm_model"),
        },
    )
    runner = SandboxRunner(REPO_PATH, instance=SANDBOX_INSTANCE)
    orchestrator = HealingOrchestrator(
        model=settings.get("llm_model") or "",
        runner=runner,
        state_dir=STATE_DIR,
        api_base=settings.get("llm_api_base"),
        progress=progress,
        llm_timeout_seconds=LLM_TIMEOUT_SECONDS,
        api_key=settings.get("llm_api_key"),
        llm_retries=LLM_RETRIES,
        llm_retry_wait_seconds=LLM_RETRY_WAIT_SECONDS,
        known_secrets=tuple(settings.secret_values()),
    )

    outcome = orchestrator.heal(event=event, sandbox_cfg=config.sandbox, context=context)

    pr_result = None
    if outcome.status == "fixed":
        pr_result = _open_pr(agent, event, outcome, config.sandbox)
        progress("pr", {"message": pr_result.message, "url": pr_result.pr_url})

    event_store.save_outcome(
        event_id=event.event_id,
        agent_name=agent.name,
        outcome=outcome,
        pr_info=pr_result,
    )
    logger.info(
        "Incidente %s (%s) finalizado: status=%s iterações=%d pr=%s",
        event.event_id,
        agent.name,
        outcome.status,
        outcome.iterations_used,
        pr_result.pr_url if pr_result and pr_result.pr_url else "draft/none",
    )
    notify(
        build_alert(
            event,
            "fixed" if outcome.status == "fixed" else "not_fixed",
            agent_name=agent.name,
            outcome=outcome,
            pr_url=pr_result.pr_url if pr_result else None,
        ),
        progress,
    )


def _save_new_event(event: ErrorEvent) -> None:
    try:
        event_store.save_event(event)
    except FileExistsError:
        raise HTTPException(status_code=409, detail="event_id já recebido") from None


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


@app.get("/incidents", dependencies=PROTECTED)
def list_incidents(limit: int = 20) -> dict[str, list[dict[str, Any]]]:
    return {"incidents": event_store.list_recent_outcomes(limit=min(max(1, limit), 200))}


def sanitize_incoming_event(event: ErrorEvent, *, external_adapter: bool = False) -> ErrorEvent:
    """Redação defensiva na entrada do daemon, antes de gravar qualquer dado em disco.

    Redige os campos sensíveis de cabeçalhos, query e corpo e tira os segredos das URLs na
    mensagem e nas causas. Para adaptadores externos, mascara também dados pessoais na
    mensagem e na requisição; nos eventos do SDK, o valor pode ser necessário para
    reproduzir o erro.
    """
    message = redact_secret_patterns(strip_url_secrets(event.exception_message))
    if external_adapter:
        message = mask_personal_data(message)

    exception_url = (
        strip_url_secrets(event.exception_url) if event.exception_url is not None else None
    )

    causes = [
        cause.model_copy(
            update={
                "message": (
                    mask_personal_data(redact_secret_patterns(strip_url_secrets(cause.message)))
                    if external_adapter
                    else redact_secret_patterns(strip_url_secrets(cause.message))
                ),
                "url": strip_url_secrets(cause.url) if cause.url is not None else None,
            }
        )
        for cause in event.causes
    ]

    frames = [
        frame.model_copy(
            update={
                "code_line": (
                    redact_secret_patterns(strip_url_secrets(frame.code_line))
                    if frame.code_line is not None
                    else None
                )
            }
        )
        for frame in event.frames
    ]

    request_ctx = event.request
    if request_ctx is not None:
        redacted_headers = redact_value(request_ctx.headers)
        redacted_query = redact_value(request_ctx.query_params)
        redacted_body = redact_body(request_ctx.body)
        # Links de redefinição de senha e convites levam o token no próprio caminho.
        path = redact_secret_patterns(request_ctx.path)
        if external_adapter:
            redacted_headers = mask_personal_values(redacted_headers)
            redacted_query = mask_personal_values(redacted_query)
            redacted_body = mask_personal_values(redacted_body)
            path = mask_personal_values(path)
        request_ctx = request_ctx.model_copy(
            update={
                "path": path,
                "headers": {str(k): str(v) for k, v in redacted_headers.items()},
                "query_params": {str(k): str(v) for k, v in redacted_query.items()},
                "body": redacted_body,
            }
        )

    return event.model_copy(
        update={
            "exception_message": message,
            "exception_url": exception_url,
            "causes": causes,
            "frames": frames,
            "request": request_ctx,
        }
    )


def _scope_label(value: str) -> str:
    """O nome do arquivo e o tipo da exceção também vêm da requisição."""
    cleaned = mask_personal_data(_scrub(value, max_chars=0))
    return "".join(c if c.isprintable() else " " for c in cleaned[:200]).strip() or "?"


def enqueue_error_event(
    event: ErrorEvent,
    background_tasks: BackgroundTasks,
    *,
    external_adapter: bool = False,
) -> dict[str, str]:
    """Caminho comum de ingestão: valida id, redige na entrada, tria, cooldown e enfileira."""
    if not is_safe_event_id(event.event_id):
        raise HTTPException(status_code=422, detail="event_id inválido")
    if event_store.has_event(event.event_id):
        # Reenviar um event_id já salvo sobrescreveria o incidente e misturaria as linhas
        # do tempo; o SDK gera um uuid novo a cada erro.
        raise HTTPException(status_code=409, detail="event_id já recebido")
    # Redação defensiva sempre antes de triagem, gravação ou enfileiramento.
    try:
        event = sanitize_incoming_event(event, external_adapter=external_adapter)
        event.model_dump_json()
    except (RecursionError, ValueError):
        # Corpo aninhado demais ou texto que não é Unicode válido: recusa antes do cooldown.
        raise HTTPException(status_code=422, detail="Evento com conteúdo inválido.") from None
    config = load_scope_config(SCOPE_FILE)
    agent = match_agent_for_file(event.culprit_file, config)

    # Triagem antes do escopo: a falha de um serviço de terceiros costuma nascer em código
    # compartilhado (cliente HTTP, sessão do banco) que nenhum agente cuida.
    diagnosis = triage_event(event, config)
    if diagnosis is not None:
        allowed = cooldown_store.should_process(
            fingerprint=external_fingerprint(diagnosis),
            agent_name="external",
            cooldown_minutes=(
                agent.guardrails.cooldown_minutes if agent else EXTERNAL_COOLDOWN_MINUTES
            ),
        )
        if not allowed:
            return {"status": "deduplicated", "external": diagnosis.service}
        agent_name = agent.name if agent else None
        _save_new_event(event)
        event_store.append_progress(event.event_id, "received", {"agent": agent_name})
        background_tasks.add_task(_run_external_job, event, diagnosis, agent_name)
        return {"status": "external", "service": diagnosis.service, "event_id": event.event_id}

    if agent is None:
        filename = _scope_label(event.culprit_file)
        event_store.record_ignored_scope(filename)
        logger.warning(
            "Evento ignorado: %s em %s, fora dos owner_paths de todos os agentes",
            _scope_label(event.exception_type),
            filename,
        )
        return {"status": "ignored", "reason": "file_outside_any_agent_scope"}

    allowed = cooldown_store.should_process(
        fingerprint=event.fingerprint,
        agent_name=agent.name,
        cooldown_minutes=agent.guardrails.cooldown_minutes,
    )
    if not allowed:
        return {"status": "deduplicated", "agent": agent.name}

    _save_new_event(event)
    event_store.append_progress(event.event_id, "received", {"agent": agent.name})
    background_tasks.add_task(_run_healing_job, event)
    return {"status": "queued", "agent": agent.name, "event_id": event.event_id}


@app.post("/events", status_code=202, dependencies=PROTECTED)
def ingest_event(event: ErrorEvent, background_tasks: BackgroundTasks) -> dict[str, str]:
    return enqueue_error_event(event, background_tasks)


# --- Painel (/ui) ---


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/ui")


@app.get("/ui", response_class=HTMLResponse, include_in_schema=False)
def ui() -> HTMLResponse:
    nonce = secrets.token_urlsafe(18)
    html = UI_PAGE.read_text(encoding="utf-8").replace("<script>", f'<script nonce="{nonce}">', 1)
    csp = (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' data: blob:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "frame-ancestors 'none'"
    )
    return HTMLResponse(html, headers={"Content-Security-Policy": csp})


@app.get("/api/info", dependencies=PROTECTED)
def info() -> dict[str, Any]:
    try:
        agents = [agent.name for agent in load_scope_config(SCOPE_FILE).agents]
    except SCOPE_ERRORS:
        agents = []
    return {
        "version": __version__,
        "repo_path": str(REPO_PATH),
        "state_dir": str(STATE_DIR.resolve()),
        "model": settings.get("llm_model"),
        "models": settings.models_view(),
        "agents": agents,
    }


@app.get("/api/incidents", dependencies=PROTECTED)
def api_incidents(
    limit: int = 50,
    since: str | None = None,
    until: str | None = None,
    q: str | None = None,
    agent: str | None = None,
    status: str | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, list[dict[str, Any]]]:
    try:
        since_dt = parse_date_bound(since, end_of_day=False) if since else None
        until_dt = parse_date_bound(until, end_of_day=True) if until else None
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail="Data inválida: use YYYY-MM-DD ou ISO-8601."
        ) from exc
    if since_dt is not None and until_dt is not None and since_dt > until_dt:
        raise HTTPException(
            status_code=422,
            detail="A data inicial (since) não pode ser maior que a final (until).",
        )
    bounded = min(max(1, limit), 500)
    return {
        "incidents": event_store.list_incidents(
            limit=bounded,
            offset=offset,
            since=since_dt,
            until=until_dt,
            query=q,
            agent=agent,
            status=status,
        )
    }


@app.get("/api/agents", dependencies=PROTECTED)
def api_agents() -> dict[str, list[dict[str, Any]]]:
    """Agentes declarados no agent-scope.yaml com o escopo e a memória de invariantes."""
    try:
        config = load_scope_config(SCOPE_FILE)
    except SCOPE_ERRORS:
        return {"agents": []}
    return {
        "agents": [
            {
                "name": agent.name,
                "owner_paths": list(agent.owner_paths),
                "read_only_context": list(agent.read_only_context),
                "lint_command": agent.lint_command,
                "guidance": list(agent.guidance),
                "proactive": {
                    "enabled": agent.proactive.enabled,
                    "trigger_on_pr": agent.proactive.trigger_on_pr,
                    "max_edge_tests_per_pr": agent.proactive.max_edge_tests_per_pr,
                },
                "memory": event_store.read_agent_memory(agent.name),
            }
            for agent in config.agents
        ]
    }


@app.get("/api/proactive", dependencies=PROTECTED)
def api_proactive(limit: int = 20) -> dict[str, list[dict[str, Any]]]:
    """Relatórios de auditoria proativa de Pull Requests salvos na pasta de estado."""
    bounded = min(max(1, limit), 100)
    return {"reports": event_store.list_proactive_reports(limit=bounded)}


@app.get("/api/proactive/{report_id}", dependencies=PROTECTED)
def api_proactive_detail(report_id: str) -> dict[str, Any]:
    """Detalhe completo de uma auditoria proativa (achados, código do teste e evidência)."""
    report = event_store.proactive_report_detail(report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Relatório proativo não encontrado")
    return report


class SimulateRequest(BaseModel):
    culprit_file: str
    exception_type: str = "ValueError"
    exception_message: str = ""
    culprit_function: str = "handler"
    exception_module: str | None = None
    exception_url: str | None = None
    exception_status_code: int | None = None


@app.post("/api/simulate", dependencies=PANEL_ACTION)
def api_simulate(body: SimulateRequest) -> dict[str, Any]:
    """Testa roteamento, contexto AST e triagem sem gravar nem acionar LLM/Docker."""
    try:
        config = load_scope_config(SCOPE_FILE)
    except SCOPE_ERRORS as exc:
        raise HTTPException(
            status_code=409,
            detail="agent-scope.yaml indisponível ou inválido; não foi possível simular.",
        ) from exc
    return simulate_incident(
        repo_path=REPO_PATH,
        state_dir=STATE_DIR,
        config=config,
        culprit_file=body.culprit_file,
        exception_type=body.exception_type,
        exception_message=body.exception_message,
        culprit_function=body.culprit_function,
        exception_module=body.exception_module,
        exception_url=body.exception_url,
        exception_status_code=body.exception_status_code,
    )


class MemoryNoteBody(BaseModel):
    note: str


class ManualResponseBody(BaseModel):
    content: str


def _require_configured_agent(agent_name: str) -> None:
    try:
        names = {agent.name for agent in load_scope_config(SCOPE_FILE).agents}
    except SCOPE_ERRORS:
        names = set()
    if agent_name not in names:
        raise HTTPException(status_code=404, detail="Agente não encontrado no agent-scope.yaml")


@app.post("/api/agents/{agent_name}/memory", status_code=201, dependencies=PANEL_ACTION)
def api_add_agent_memory(agent_name: str, body: MemoryNoteBody) -> dict[str, Any]:
    """Adiciona um invariante de domínio à memória do agente a partir do painel."""
    _require_configured_agent(agent_name)
    try:
        memory = event_store.add_agent_memory(agent_name, body.note)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"agent": agent_name, "memory": memory}


@app.delete("/api/agents/{agent_name}/memory/{index}", dependencies=PANEL_ACTION)
def api_delete_agent_memory(agent_name: str, index: int) -> dict[str, Any]:
    """Remove um invariante da memória do agente pelo índice."""
    _require_configured_agent(agent_name)
    try:
        memory = event_store.delete_agent_memory(agent_name, index)
    except IndexError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"agent": agent_name, "memory": memory}


def _active_cooldowns(limit: int) -> list[dict[str, Any]]:
    """Lista só o que o cooldown ainda bloquearia; linhas expiradas ficam no banco."""
    try:
        config = load_scope_config(SCOPE_FILE)
    except SCOPE_ERRORS:
        config = None
    by_agent = (
        {agent.name: agent.guardrails.cooldown_minutes for agent in config.agents}
        if config is not None
        else {}
    )
    now = datetime.now(UTC)
    active: list[dict[str, Any]] = []
    for entry in cooldown_store.list_entries(limit=200):
        agent_name = entry["agent_name"]
        # Entradas externas não pertencem a um agente configurado; usam o prazo padrão.
        # Limitação conhecida: quando o arquivo tem agente, enqueue_error_event usa o
        # cooldown_minutes desse agente, mas o banco grava agent_name="external".
        # Assim a entrada some da lista pelo prazo padrão antes do fim do bloqueio real.
        minutes = (
            EXTERNAL_COOLDOWN_MINUTES if agent_name == "external" else by_agent.get(agent_name)
        )
        if minutes is None:
            # Agente removido do agent-scope.yaml não bloqueia mais nada.
            continue
        try:
            triggered_at = datetime.fromisoformat(entry["last_triggered_at"])
        except (TypeError, ValueError):
            continue
        if now - triggered_at < timedelta(minutes=minutes):
            active.append(entry)
            if len(active) >= limit:
                break
    return active


@app.get("/api/cooldowns", dependencies=PROTECTED)
def api_cooldowns(limit: int = 50) -> dict[str, list[dict[str, Any]]]:
    """Fingerprints que ainda seriam deduplicados agora."""
    bounded = min(max(1, limit), 200)
    return {"cooldowns": _active_cooldowns(limit=bounded)}


@app.delete("/api/ignored-scope", dependencies=PANEL_ACTION)
def api_clear_ignored_scope() -> dict[str, bool]:
    """Limpa o aviso de eventos fora do escopo sem alterar os incidentes."""
    event_store.clear_ignored_scope()
    return {"cleared": True}


@app.delete("/api/cooldowns", dependencies=PANEL_ACTION)
def api_clear_cooldowns(fingerprint: str | None = None) -> dict[str, Any]:
    """Limpa um cooldown específico ou todos, permitindo retestar o erro imediatamente."""
    removed = cooldown_store.clear(fingerprint=fingerprint)
    return {"removed": removed, "cooldowns": _active_cooldowns(limit=50)}


@app.get("/api/incidents/{event_id}", dependencies=PROTECTED)
def api_incident(event_id: str) -> dict[str, Any]:
    detail = event_store.incident_detail(event_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Incidente não encontrado")
    return detail


@app.get("/api/incidents/{event_id}/diff", dependencies=PROTECTED)
def api_incident_diff(event_id: str) -> dict[str, Any]:
    """Linhas que a correção muda em cada arquivo, contra o commit em que o erro aconteceu."""
    detail = event_store.incident_detail(event_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Incidente não encontrado")
    outcome = (detail["outcome"] or {}).get("outcome") or {}
    if not outcome.get("patches"):
        raise HTTPException(status_code=404, detail="Este incidente não tem correção para mostrar")
    try:
        return patch_diff(
            REPO_PATH,
            detail["event"]["commit_sha"],
            outcome["patches"],
            outcome.get("repro_test_path"),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail="O commit do incidente não está no repositório desta aplicação",
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("O Git falhou ao montar o diff: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="O Git não conseguiu montar o diff") from exc


@app.get(
    "/api/incidents/{event_id}/patch",
    response_class=PlainTextResponse,
    dependencies=PROTECTED,
)
def api_incident_patch(event_id: str) -> PlainTextResponse:
    """Exporta a correção validada e o teste de regressão como arquivo `.patch` (`git apply`)."""
    if not is_safe_event_id(event_id):
        raise HTTPException(status_code=422, detail="event_id inválido")
    detail = event_store.incident_detail(event_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Incidente não encontrado")
    outcome = (detail["outcome"] or {}).get("outcome") or {}
    if not outcome.get("patches"):
        raise HTTPException(status_code=404, detail="Este incidente não tem correção para exportar")
    try:
        patch_text = unified_patch(
            REPO_PATH,
            detail["event"]["commit_sha"],
            outcome["patches"],
            outcome.get("repro_test_path"),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail="O commit do incidente não está no repositório desta aplicação",
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("O Git falhou ao montar o patch: %s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="O Git não conseguiu montar o patch") from exc
    return PlainTextResponse(
        patch_text,
        media_type="text/x-diff; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="repromend-{event_id}.patch"'},
    )


@app.post("/api/incidents/{event_id}/manual-response", dependencies=PANEL_ACTION)
def api_submit_manual_response(event_id: str, body: ManualResponseBody) -> dict[str, Any]:
    """Recebe a resposta JSON do modo manual direto pelo painel e libera o ciclo."""
    if not event_store.has_event(event_id):
        raise HTTPException(status_code=404, detail="Incidente não encontrado")
    try:
        stem = event_store.submit_manual_response(event_id, body.content)
    except LookupError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"ok": True, "exchange": stem}


@app.post("/api/incidents/{event_id}/replay", status_code=202, dependencies=PANEL_ACTION)
def api_replay(event_id: str, background_tasks: BackgroundTasks) -> dict[str, str]:
    """Roda o ciclo de novo num incidente salvo (por exemplo, um que parou com o modelo
    sobrecarregado). Ignora o cooldown: foi pedido por alguém no painel."""
    if not event_store.has_event(event_id):
        raise HTTPException(status_code=404, detail="Incidente não encontrado")
    with _replay_lock:
        if event_store.is_running(event_id):
            raise HTTPException(
                status_code=409, detail="O ciclo deste incidente ainda está rodando"
            )
        event = event_store.load_event(event_id)
        config = load_scope_config(SCOPE_FILE)
        if triage_event(event, config) is not None:
            raise HTTPException(
                status_code=422,
                detail="Falha de serviço externo: não há o que corrigir no código",
            )
        agent = match_agent_for_file(event.culprit_file, config)
        if agent is None:
            raise HTTPException(
                status_code=422, detail="O arquivo do erro não pertence a nenhum agente"
            )
        event_store.start_replay(event_id)
        event_store.append_progress(event_id, "received", {"agent": agent.name})
    background_tasks.add_task(_run_healing_job, event)
    return {"status": "queued", "agent": agent.name, "event_id": event_id}


# --- Painel: status ao vivo e conexões ---

_docker_cache: dict[str, Any] = {"at": 0.0, "value": None}
DOCKER_CACHE_SECONDS = 10


def _docker_status() -> dict[str, Any]:
    """Docker no ar e quantos containers da sandbox deste daemon estão rodando."""
    now = time.monotonic()
    if _docker_cache["value"] is not None and now - _docker_cache["at"] < DOCKER_CACHE_SECONDS:
        return _docker_cache["value"]
    try:
        import docker

        client = docker.from_env(timeout=3)
        version = client.version().get("Version")
        running = client.containers.list(filters={"label": f"{SANDBOX_LABEL}={SANDBOX_INSTANCE}"})
        value = {"ok": True, "version": version, "sandbox_containers": len(running)}
    except Exception as exc:
        value = {"ok": False, "message": f"Docker fora do ar ({type(exc).__name__})"}
    _docker_cache.update(at=now, value=value)
    return value


_state_cache: dict[str, Any] = {"at": None, "value": None}
STATE_CACHE_SECONDS = 10


def _state_problem() -> dict[str, str] | None:
    """O painel pergunta a cada 2 s; o Git só roda de novo depois de alguns segundos."""
    now = time.monotonic()
    if _state_cache["at"] is None or now - _state_cache["at"] >= STATE_CACHE_SECONDS:
        _state_cache.update(at=now, value=state_problem(STATE_DIR))
    return _state_cache["value"]


def _recent_activity(limit: int = 25) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for incident in event_store.list_incidents(limit=15):
        for entry in event_store.read_progress(incident["event_id"])[-limit:]:
            entries.append(
                {
                    "at": entry.get("at"),
                    "step": entry.get("step"),
                    "event_id": incident["event_id"],
                    "exception_type": incident.get("exception_type"),
                }
            )
    entries.sort(key=lambda e: e.get("at") or "", reverse=True)
    return entries[:limit]


# Quantos incidentes recentes entram na atividade paginada: cada um é um arquivo de
# linha do tempo lido a cada página pedida.
ACTIVITY_INCIDENTS = 200
MAX_ACTIVITY_PER_PAGE = 100


@app.get("/api/activity", dependencies=PROTECTED)
def api_activity(page: int = 1, per_page: int = 15) -> dict[str, Any]:
    """Passos de todos os incidentes recentes, do mais novo ao mais antigo, em páginas."""
    page = max(1, page)
    per_page = min(max(1, per_page), MAX_ACTIVITY_PER_PAGE)
    entries: list[dict[str, Any]] = []
    for incident in event_store.list_incidents(limit=ACTIVITY_INCIDENTS):
        for entry in event_store.read_progress(incident["event_id"]):
            entries.append(
                {
                    "at": entry.get("at"),
                    "step": entry.get("step"),
                    "event_id": incident["event_id"],
                    "exception_type": incident.get("exception_type"),
                }
            )
    entries.sort(key=lambda e: e.get("at") or "", reverse=True)
    total = len(entries)
    pages = max(1, -(-total // per_page))
    page = min(page, pages)
    start = (page - 1) * per_page
    return {
        "entries": entries[start : start + per_page],
        "total": total,
        "page": page,
        "pages": pages,
        "per_page": per_page,
    }


def _last_event() -> tuple[float | None, int]:
    """Momento do último evento recebido e quantos chegaram nas últimas 24 h."""
    cutoff = time.time() - 86400
    last, recent = None, 0
    for path in event_store.events_dir.glob("*.json"):
        mtime = path.stat().st_mtime
        last = mtime if last is None else max(last, mtime)
        recent += mtime >= cutoff
    return last, recent


def _connections_summary() -> dict[str, Any]:
    model = settings.get("llm_model") or ""
    manual = is_manual_model(model)
    return {
        "llm": {
            "model": model,
            "manual": manual,
            "ready": manual or bool(settings.get("llm_api_key") or settings.get("llm_api_base")),
        },
        "github": {
            "repo": settings.get("github_repo"),
            "mode": "rascunho"
            if settings.get_bool("pr_dry_run")
            or not (settings.get("github_token") and settings.get("github_repo"))
            else "pr",
        },
        "alerts": {"ready": alerts.webhook_url() is not None},
        "webhooks": {
            "github": _github_webhook_secret() is not None,
            "sentry": _sentry_webhook_secret() is not None,
        },
        "computer": {"notifications": desktop.mode(), "available": desktop.problem() is None},
    }


_ACTIVE_STATUSES = frozenset({"received", "queued", "running", "waiting_llm"})


def _active_incidents(incidents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Incidentes ativos agora com o passo exato onde o fluxo está parado ou rodando."""
    active: list[dict[str, Any]] = []
    for inc in incidents:
        if inc.get("status") not in _ACTIVE_STATUSES:
            continue
        event_id = str(inc["event_id"])
        progress = event_store.read_progress(event_id)
        last = progress[-1] if progress else {}
        active.append(
            {
                "event_id": event_id,
                "exception_type": inc.get("exception_type"),
                "culprit_file": inc.get("culprit_file"),
                "agent": inc.get("agent"),
                "status": inc.get("status"),
                "last_step": last.get("step") or inc.get("last_step"),
                "phase": last.get("phase"),
                "attempt": last.get("attempt"),
                "manual": bool(last.get("manual")),
                "updated_at": last.get("at") or inc.get("updated_at"),
            }
        )
    return active[:12]


@app.get("/api/security", dependencies=PROTECTED)
def api_security() -> dict[str, Any]:
    """Checagens de segurança ao vivo do daemon, sandbox, escopo e pasta de estado."""
    return run_security_checks(SCOPE_FILE, STATE_DIR, settings)


@app.get("/api/status", dependencies=PROTECTED)
def api_status() -> dict[str, Any]:
    incidents = event_store.list_incidents(limit=500)
    by_status: dict[str, int] = {}
    for incident in incidents:
        by_status[incident["status"]] = by_status.get(incident["status"], 0) + 1
    last_event, events_24h = _last_event()
    with _jobs_lock:
        jobs = dict(_jobs)
    return {
        "started_at": STARTED_AT,
        "now": time.time(),
        "jobs": {**jobs, "max": MAX_CONCURRENT_JOBS},
        "docker": _docker_status(),
        "repo_problem": repo_problem(REPO_PATH, SCOPE_FILE),
        "state_problem": _state_problem(),
        "incidents": {"total": len(incidents), "by_status": by_status},
        "active_incidents": _active_incidents(incidents),
        "ignored_scope": event_store.ignored_scope(),
        "token_usage": TokenUsageStore(STATE_DIR).summary(),
        "last_event_at": last_event,
        "events_24h": events_24h,
        "connections": _connections_summary(),
        "activity": _recent_activity(),
    }


@app.get("/api/settings", dependencies=PROTECTED)
def api_settings() -> dict[str, Any]:
    return {
        "fields": settings.public_view(),
        "models": settings.models_view(),
        "file": str(settings.path.resolve()),
    }


@app.put("/api/settings", dependencies=PANEL_ACTION)
def api_update_settings(changes: dict[str, Any]) -> dict[str, Any]:
    try:
        settings.update(changes)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    # Só nomes da lista fixa de campos vão para o log, nunca texto vindo da requisição.
    changed = [field.name for field in SETTINGS_FIELDS if field.name in changes]
    logger.info("Configurações alteradas pelo painel: %s", ", ".join(changed))
    return api_settings()


class ModelRef(BaseModel):
    model: str


class ModelToSave(ModelRef):
    api_key: str | None = None
    api_base: str | None = None


def _change_models(change: Callable[[], Any]) -> dict[str, Any]:
    try:
        change()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return api_settings()


# O nome do modelo tem barra (provedor/modelo), então vai no corpo e não na URL.
@app.post("/api/models", dependencies=PANEL_ACTION)
def api_save_model(new: ModelToSave) -> dict[str, Any]:
    """Guarda um modelo sem trocar o que está em uso; `saved_model` é o nome completo."""
    name = ""

    def save() -> None:
        nonlocal name
        name = settings.save_model(new.model, new.api_key, new.api_base)

    return {**_change_models(save), "saved_model": name}


@app.post("/api/models/activate", dependencies=PANEL_ACTION)
def api_activate_model(ref: ModelRef) -> dict[str, Any]:
    """Passa a usar um modelo salvo. Um ciclo que já começou termina com o anterior."""
    return _change_models(lambda: settings.activate_model(ref.model))


@app.post("/api/models/remove", dependencies=PANEL_ACTION)
def api_remove_model(ref: ModelRef) -> dict[str, Any]:
    return _change_models(lambda: settings.remove_model(ref.model))


def _scrub(text: str, *, max_chars: int = 400) -> str:
    """Remove chaves configuradas, credenciais em URL e padrões de API key."""
    return redact_message(text, settings.secret_values(), max_chars=max_chars)


_LLM_ERRORS = (
    ("AuthenticationError", "O provedor recusou a chave. Confira a chave e o modelo."),
    ("PermissionDeniedError", "A chave não tem acesso a este modelo."),
    ("NotFoundError", "O provedor não encontrou este modelo. Confira o nome."),
    ("RateLimitError", "Limite de uso do provedor atingido. Tente de novo mais tarde."),
    ("Timeout", "O provedor demorou demais para responder."),
    ("APIConnectionError", "Sem conexão com o provedor. Confira a URL e a rede."),
    ("ServiceUnavailableError", "O provedor está fora do ar ou sobrecarregado agora."),
    ("BadRequestError", "O provedor recusou o pedido. Confira o nome do modelo."),
)


def _llm_error_message(exc: Exception) -> str:
    names = {cls.__name__ for cls in type(exc).__mro__}
    for name, message in _LLM_ERRORS:
        if name in names:
            return message
    return "A chamada ao modelo falhou. O detalhe está no log do daemon."


@app.post("/api/connections/llm/test", dependencies=PANEL_ACTION)
def api_test_llm(ref: ModelRef | None = None) -> dict[str, Any]:
    """Chama o modelo em uso ou, com `model`, um dos salvos (para testar antes de trocar)."""
    model = settings.get("llm_model") or ""
    api_key, api_base = settings.get("llm_api_key"), settings.get("llm_api_base")
    if ref is not None and ref.model != model:
        if not settings.has_model(ref.model):
            raise HTTPException(status_code=422, detail="Este modelo não está na lista.")
        model = ref.model
        access = settings.model_access(model)
        api_key, api_base = access.api_key, access.api_base
    if is_manual_model(model):
        return {
            "ok": True,
            "message": "Modo manual: os pedidos viram arquivos na pasta de estado, sem chamar API.",
        }
    extra: dict[str, Any] = {}
    if api_base:
        extra["api_base"] = api_base
    if api_key:
        extra["api_key"] = api_key
    # Antes do cronômetro: a primeira importação leva segundos e não é demora do modelo.
    llm = _litellm()
    started = time.monotonic()
    try:
        llm.completion(
            model=model,
            messages=[{"role": "user", "content": "Responda apenas: ok"}],
            max_tokens=5,
            timeout=30,
            drop_params=True,
            **extra,
        )
    except Exception as exc:
        # O detalhe do provedor fica no log do daemon; o painel recebe uma frase pronta
        # pelo tipo do erro, sem texto da exceção.
        logger.warning("Teste de conexão com %s falhou: %s", model, _scrub(repr(exc)))
        return {"ok": False, "message": _llm_error_message(exc)}
    elapsed = int((time.monotonic() - started) * 1000)
    return {"ok": True, "message": f"{model} respondeu em {elapsed} ms.", "latency_ms": elapsed}


def _litellm() -> Any:
    cached = globals().get("litellm")
    if cached is not None:
        return cached
    import litellm

    globals()["litellm"] = litellm
    return litellm


def __getattr__(name: str) -> Any:
    if name == "litellm":
        return _litellm()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@app.post("/api/connections/github/test", dependencies=PANEL_ACTION)
def api_test_github() -> dict[str, Any]:
    token, repo_name = settings.get("github_token"), settings.get("github_repo")
    if not token or not repo_name:
        return {"ok": False, "message": "Falta o token ou o repositório."}
    base = settings.get("github_base_branch") or "main"
    try:
        from github import Auth, Github, GithubException

        repo = Github(auth=Auth.Token(token), timeout=15).get_repo(repo_name)
        can_push = bool(repo.permissions and repo.permissions.push)
        try:
            repo.get_branch(base)
            base_ok = True
        except GithubException:
            base_ok = False
    except GithubException as exc:
        detail = exc.data.get("message", "") if isinstance(exc.data, dict) else ""
        return {"ok": False, "message": _scrub(f"O GitHub respondeu {exc.status}: {detail}")}
    except Exception as exc:
        return {"ok": False, "message": _scrub(f"Sem conexão com o GitHub: {type(exc).__name__}")}
    problems = []
    if not can_push:
        problems.append("o token não tem permissão de escrita (precisa criar branch e PR)")
    if not base_ok:
        problems.append(f"a branch base '{base}' não existe")
    if problems:
        return {"ok": False, "message": f"{repo.full_name}: " + "; ".join(problems) + "."}
    mode = " (só rascunho ligado)" if settings.get_bool("pr_dry_run") else ""
    return {"ok": True, "message": f"{repo.full_name}: acesso de escrita, base '{base}'{mode}."}


@app.post("/api/connections/alerts/test", dependencies=PANEL_ACTION)
def api_test_alerts() -> dict[str, Any]:
    url = alerts.webhook_url()
    if url is None:
        return {"ok": False, "message": "Configure a URL do webhook (http ou https)."}
    ok, detail = alerts.send_alert(alerts.sample_alert(), url, alerts.alert_token())
    return {"ok": ok, "message": _scrub(f"Alerta de teste: {detail}")}


def sdk_install_command() -> str | None:
    """Comando para instalar o SDK na aplicação: o pacote não está no PyPI, então vem da
    pasta do código-fonte deste ReproMend (a do pyproject.toml), quando ela existe."""
    root = Path(__file__).resolve().parents[3]
    if (root / "pyproject.toml").is_file() and (root / "src" / "repromend").is_dir():
        return f'pip install "{root}[sdk]"'
    return None


@app.get("/api/connections/sdk", dependencies=PROTECTED)
def api_sdk_info(request: Request) -> dict[str, Any]:
    public = (settings.get("public_url") or "").rstrip("/")
    base = public or str(request.base_url).rstrip("/")
    last_event, events_24h = _last_event()
    return {
        "install_command": sdk_install_command(),
        "events_url": f"{base}/events",
        "health_url": f"{base}/health",
        "token_required": configured_token() is not None,
        "last_event_at": last_event,
        "events_24h": events_24h,
    }


# --- Modo proativo: webhook do GitHub ---

GITHUB_WEBHOOK_SECRET_ENV = "REPROMEND_GITHUB_WEBHOOK_SECRET"
GITHUB_WEBHOOK_PATH = "/webhooks/github"
SENTRY_WEBHOOK_PATH = "/ingest/sentry"
MAX_WEBHOOK_BYTES = 5 * 1024 * 1024
WEBHOOK_TEST_TIMEOUT_SECONDS = 15
GIT_FETCH_TIMEOUT_SECONDS = 60
PROACTIVE_PR_ACTIONS = frozenset({"opened", "synchronize", "reopened"})


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _github_webhook_secret() -> str | None:
    return (settings.get("github_webhook_secret") or "").strip() or None


def _verify_github_signature(secret: str, raw_body: bytes, signature: str | None) -> bool:
    if not signature:
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    # Em bytes: com texto, um caractere fora do ASCII no cabeçalho vira TypeError (500).
    return hmac.compare_digest(signature.strip().encode(), expected.encode())


async def _read_webhook_body(request: Request) -> bytes:
    """Lê o corpo bruto do webhook respeitando o teto de 5 MB (mesmo sem Content-Length)."""
    length = request.headers.get("content-length")
    if length is not None and length.isdigit() and int(length) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413, detail="Payload do webhook grande demais.")
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > MAX_WEBHOOK_BYTES:
            raise HTTPException(status_code=413, detail="Payload do webhook grande demais.")
        buf.extend(chunk)
    return bytes(buf)


def _git_fetch_commit(repo_path: Path, sha: str) -> None:
    validate_git_ref(sha, "sha")
    present = subprocess.run(
        ["git", "-C", str(repo_path), "cat-file", "-e", f"{sha}^{{commit}}"],
        capture_output=True,
        timeout=GIT_FETCH_TIMEOUT_SECONDS,
        check=False,
    )
    if present.returncode == 0:
        return  # já está no repositório local: não depende da rede nem do remoto
    result = subprocess.run(
        ["git", "-C", str(repo_path), "fetch", "origin", sha],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=GIT_FETCH_TIMEOUT_SECONDS,
        check=False,
        # Sem ninguém no terminal, o git ficaria esperando uma senha até o limite de tempo.
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"},
        stdin=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"código de saída {result.returncode}"
        raise RuntimeError(f"git fetch origin {sha} falhou: {detail}")


def _safe_proactive_agent_slug(agent_name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "-" for c in agent_name) or "agente"


def _save_proactive_report(
    state_dir: Path, pr_number: int, head_sha: str, agent_name: str, report_json: str
) -> Path:
    proactive_dir = state_dir / "proactive"
    proactive_dir.mkdir(parents=True, exist_ok=True)
    slug = _safe_proactive_agent_slug(agent_name)
    report_path = proactive_dir / f"{pr_number}-{head_sha[:12]}-{slug}.json"
    report_path.write_text(report_json, encoding="utf-8")
    return report_path


def _audit_pr_background(
    *,
    base_sha: str,
    head_sha: str,
    pr_number: int,
    repo_full_name: str | None,
    title: str,
) -> str:
    """Audita o PR e devolve um resumo do que foi feito, para o registro de entregas."""
    audited, proven = 0, 0
    for sha in (head_sha, base_sha):
        _git_fetch_commit(REPO_PATH, sha)

    config = load_scope_config(SCOPE_FILE)
    changesets = collect_changesets(
        REPO_PATH,
        base_sha,
        head_sha,
        config,
        repo=repo_full_name,
        pr_number=pr_number,
        title=title,
    )
    agents_by_name = {agent.name: agent for agent in config.agents}
    model = settings.get("llm_model") or ""
    drafts_dir = STATE_DIR / "pr_drafts"

    for changeset in changesets:
        agent = agents_by_name[changeset.agent_name]
        if not agent.proactive.trigger_on_pr:
            continue
        # Mesmo orquestrador do ciclo normal: a chave e a URL salvas no painel, o timeout e
        # as novas tentativas só chegam ao modelo por ele.
        runner = SandboxRunner(REPO_PATH, instance=SANDBOX_INSTANCE)
        orchestrator = HealingOrchestrator(
            model=model,
            runner=runner,
            state_dir=STATE_DIR,
            api_base=settings.get("llm_api_base"),
            llm_timeout_seconds=LLM_TIMEOUT_SECONDS,
            api_key=settings.get("llm_api_key"),
            llm_retries=LLM_RETRIES,
            llm_retry_wait_seconds=LLM_RETRY_WAIT_SECONDS,
            known_secrets=tuple(settings.secret_values()),
        )
        report = proactive_auditor.audit_changeset(
            changeset,
            agent,
            config.sandbox,
            repo_path=REPO_PATH,
            state_dir=STATE_DIR,
            model=model,
            runner=runner,
            orchestrator=orchestrator,
        )
        audited += 1
        proven += len(report.findings)
        _save_proactive_report(
            STATE_DIR,
            pr_number,
            head_sha,
            agent.name,
            report.model_dump_json(indent=2),
        )
        try:
            post_report(
                report,
                token=settings.get("github_token") or "",
                repo=settings.get("github_repo") or "",
                dry_run=settings.get_bool("pr_dry_run"),
                drafts_dir=drafts_dir,
            )
        except Exception as exc:
            # Se o GitHub falhar ao comentar, ainda guardamos o rascunho local.
            logger.warning(
                "Falha ao publicar comentário proativo do PR #%s (%s): %s",
                pr_number,
                agent.name,
                _scrub(repr(exc)),
            )
            post_report(report, dry_run=True, drafts_dir=drafts_dir)
    if not audited:
        return (
            "Nenhum agente auditou: o PR não muda arquivos de um agente com proactive.enabled "
            "e trigger_on_pr."
        )
    return f"{audited} agente(s), {proven} achado(s) provado(s)."


def _run_proactive_job(
    *,
    base_sha: str,
    head_sha: str,
    pr_number: int,
    repo_full_name: str | None,
    title: str,
    delivery_id: str | None = None,
    resumed: bool = False,
) -> bool:
    """Executa a auditoria proativa do PR dividindo os slots de concorrência do daemon."""
    try:
        if not _job_slots.acquire(blocking=False):
            _count_job("waiting", 1)
            try:
                _job_slots.acquire()
            finally:
                _count_job("waiting", -1)
        _count_job("running", 1)
        try:
            if resumed and delivery_id:
                if not webhook_log.claim_resumed_audit(delivery_id):
                    return False
            elif delivery_id and webhook_log.is_superseded_audit(delivery_id):
                webhook_log.update(
                    delivery_id, "ignored", f"PR #{pr_number}: substituído por commit mais novo."
                )
                return False
            _wait_for_docker()
            summary = _audit_pr_background(
                base_sha=base_sha,
                head_sha=head_sha,
                pr_number=pr_number,
                repo_full_name=repo_full_name,
                title=title,
            )
        finally:
            _count_job("running", -1)
            _job_slots.release()
        if delivery_id:
            webhook_log.update(delivery_id, "done", f"PR #{pr_number}: {summary}")
        return True
    except Exception as exc:
        logger.error("Auditoria proativa do PR #%s falhou: %s", pr_number, _scrub(repr(exc)))
        if delivery_id:
            detail = _scrub(f"PR #{pr_number}: {exc}", max_chars=300)
            webhook_log.update(delivery_id, "error", detail)
        return True


@app.post("/webhooks/github")
async def github_webhook(request: Request, background_tasks: BackgroundTasks) -> JSONResponse:
    """Recebe webhooks do GitHub autenticados por HMAC-SHA256 (sem token do daemon)."""
    secret = _github_webhook_secret()
    if secret is None:
        raise HTTPException(status_code=404, detail="Webhook do GitHub desativado.")

    raw_body = await _read_webhook_body(request)
    signature = request.headers.get("x-hub-signature-256")
    if not _verify_github_signature(secret, raw_body, signature):
        webhook_log.reject("github")
        raise HTTPException(status_code=401, detail="Assinatura do webhook inválida.")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (ValueError, RecursionError):
        raise HTTPException(status_code=400, detail="Payload JSON inválido.") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Payload JSON deve ser um objeto.")

    event_type = (request.headers.get("x-github-event") or "").strip()
    if event_type == "ping":
        webhook_log.record("github", "ping", "ok")
        return JSONResponse({"status": "ok"}, status_code=200)

    if event_type != "pull_request":
        webhook_log.record("github", event_type, "ignored", "Marque só o evento Pull requests.")
        return JSONResponse({"status": "ignored"}, status_code=202)

    action = payload.get("action")
    if action not in PROACTIVE_PR_ACTIONS:
        return JSONResponse({"status": "ignored"}, status_code=202)

    pr_data = payload.get("pull_request")
    if not isinstance(pr_data, dict):
        raise HTTPException(status_code=422, detail="Objeto pull_request ausente.")

    pr_number = (
        payload.get("number") if payload.get("number") is not None else pr_data.get("number")
    )
    if not isinstance(pr_number, int) or isinstance(pr_number, bool) or pr_number <= 0:
        raise HTTPException(status_code=422, detail="Número do PR inválido.")

    base_info = _as_dict(pr_data.get("base"))
    head_info = _as_dict(pr_data.get("head"))
    base_sha = base_info.get("sha")
    head_sha = head_info.get("sha")
    if not isinstance(base_sha, str) or not isinstance(head_sha, str):
        raise HTTPException(status_code=422, detail="SHAs de base e head obrigatórios.")
    try:
        validate_git_ref(base_sha, "base_sha")
        validate_git_ref(head_sha, "head_sha")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    repo_full_name = _as_dict(payload.get("repository")).get("full_name")
    if not isinstance(repo_full_name, str) or not repo_full_name:
        repo_full_name = None
    # O segredo do webhook pode estar em mais de um repositório (ou na organização). Só o
    # repositório que o daemon guarda em REPROMEND_REPO_PATH é auditado e comentado.
    configured_repo = (settings.get("github_repo") or "").strip()
    if configured_repo and (repo_full_name or "").lower() != configured_repo.lower():
        webhook_log.record(
            "github", event_type, "ignored", f"O repositório configurado é {configured_repo}."
        )
        return JSONResponse(
            {"status": "ignored", "reason": "repositório diferente do configurado"},
            status_code=202,
        )
    raw_title = pr_data.get("title")
    title = raw_title if isinstance(raw_title, str) else ""

    delivery_id = webhook_log.record(
        "github",
        event_type,
        "queued",
        f"PR #{pr_number}",
        audit={
            "base_sha": base_sha,
            "head_sha": head_sha,
            "pr_number": pr_number,
            "repo_full_name": repo_full_name,
            "title": title[:300],
        },
    )
    background_tasks.add_task(
        _run_proactive_job,
        base_sha=base_sha,
        head_sha=head_sha,
        pr_number=pr_number,
        repo_full_name=repo_full_name,
        title=title,
        delivery_id=delivery_id,
    )
    return JSONResponse(
        {"status": "queued", "pr_number": pr_number, "head_sha": head_sha},
        status_code=202,
    )


# --- Adaptadores de observabilidade: webhook do Sentry ---

SENTRY_WEBHOOK_SECRET_ENV = "REPROMEND_SENTRY_WEBHOOK_SECRET"
_sentry_adapter = SentryAdapter()


def _sentry_webhook_secret() -> str | None:
    return (settings.get("sentry_webhook_secret") or "").strip() or None


@app.post("/ingest/sentry")
async def ingest_sentry_webhook(
    request: Request, background_tasks: BackgroundTasks
) -> JSONResponse:
    """Recebe webhooks do Sentry autenticados por HMAC-SHA256 (`Sentry-Hook-Signature`)."""
    secret = _sentry_webhook_secret()
    if secret is None:
        raise HTTPException(status_code=404, detail="Webhook do Sentry desativado.")

    raw_body = await _read_webhook_body(request)
    signature = request.headers.get("sentry-hook-signature")
    if not verify_sentry_signature(secret, raw_body, signature):
        webhook_log.reject("sentry")
        raise HTTPException(status_code=401, detail="Assinatura do webhook do Sentry inválida.")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (ValueError, RecursionError):
        raise HTTPException(status_code=422, detail="Payload JSON inválido.") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Payload JSON deve ser um objeto.")

    resource = (request.headers.get("sentry-hook-resource") or "").strip() or "?"
    try:
        event = _sentry_adapter.parse_event(payload, headers=request.headers)
    except MalformedPayloadError as exc:
        webhook_log.record("sentry", resource, "error", str(exc))
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except (ValueError, RecursionError):
        webhook_log.record("sentry", resource, "error", "Evento do Sentry inválido.")
        raise HTTPException(status_code=422, detail="Evento do Sentry inválido.") from None

    if event is None:
        webhook_log.record("sentry", resource, "ignored", "Sem exceção com stack trace.")
        return JSONResponse({"status": "ignored"}, status_code=202)

    try:
        # Fora do event loop: a rota é async e isto lê e grava em disco.
        result = await run_in_threadpool(
            enqueue_error_event, event, background_tasks, external_adapter=True
        )
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        # O Sentry manda o mesmo evento como erro e como alerta: repetir não é falha.
        result = {"status": "duplicate", "event_id": event.event_id}
    outcome = str(result.get("status") or "?")
    where = f"{event.exception_type} · {event.culprit_file}"
    if outcome == "queued":
        webhook_log.record(
            "sentry",
            resource,
            "incident",
            where,
            event_id=str(result.get("event_id") or event.event_id),
        )
    else:
        webhook_log.record("sentry", resource, outcome, where)
    return JSONResponse(result, status_code=202)


# --- Painel: webhooks recebidos e avisos neste computador ---


def _webhook_base(request: Request) -> str:
    return (settings.get("public_url") or "").rstrip("/") or str(request.base_url).rstrip("/")


@app.get("/api/connections/webhooks", dependencies=PROTECTED)
def api_webhooks_info(request: Request) -> dict[str, Any]:
    """Endereço, situação e últimas entregas de cada webhook."""
    base = _webhook_base(request)
    return {
        "public": not is_loopback_host(urlsplit(base).hostname),
        "https": base.startswith("https://"),
        "github": {
            "url": f"{base}{GITHUB_WEBHOOK_PATH}",
            "enabled": _github_webhook_secret() is not None,
            **webhook_log.view("github"),
        },
        "sentry": {
            "url": f"{base}{SENTRY_WEBHOOK_PATH}",
            "enabled": _sentry_webhook_secret() is not None,
            **webhook_log.view("sentry"),
        },
    }


def _test_deliveries() -> list[tuple[str, str, bytes, dict[str, str]]]:
    """Uma entrega de teste assinada por webhook ligado. Nenhuma inicia um ciclo."""
    tests = []
    body = b'{"zen": "Teste do ReproMend"}'
    github, sentry = _github_webhook_secret(), _sentry_webhook_secret()
    if github:
        digest = hmac.new(github.encode(), body, hashlib.sha256).hexdigest()
        headers = {"X-GitHub-Event": "ping", "X-Hub-Signature-256": f"sha256={digest}"}
        tests.append(("GitHub", GITHUB_WEBHOOK_PATH, body, headers))
    if sentry:
        body = b'{"action": "created", "data": {"installation": {}}}'
        digest = hmac.new(sentry.encode(), body, hashlib.sha256).hexdigest()
        headers = {"Sentry-Hook-Resource": "installation", "Sentry-Hook-Signature": digest}
        tests.append(("Sentry", SENTRY_WEBHOOK_PATH, body, headers))
    return tests


@app.post("/api/connections/webhooks/test", dependencies=PANEL_ACTION)
def api_test_webhooks(request: Request) -> dict[str, Any]:
    """Manda uma entrega assinada para o próprio endereço, como o GitHub e o Sentry fariam."""
    tests = _test_deliveries()
    if not tests:
        return {"ok": False, "message": "Salve o segredo do GitHub ou o do Sentry primeiro."}
    base = _webhook_base(request)
    results, ok = [], True
    for name, path, body, headers in tests:
        try:
            response = httpx.post(
                f"{base}{path}",
                content=body,
                headers={**headers, "Content-Type": "application/json"},
                timeout=WEBHOOK_TEST_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            ok = False
            results.append(f"{name}: sem resposta em {base} ({type(exc).__name__})")
            continue
        ok = ok and response.is_success
        results.append(f"{name}: HTTP {response.status_code}")
    message = "; ".join(results) + "."
    if ok and is_loopback_host(urlsplit(base).hostname):
        message += (
            " Funciona nesta máquina. Para o GitHub ou o Sentry chegarem aqui, este endereço "
            "precisa estar na internet."
        )
    return {"ok": ok, "message": message}


@app.get("/api/connections/computer", dependencies=PROTECTED)
def api_computer_info() -> dict[str, Any]:
    """Se dá para avisar neste computador e se o daemon abre sozinho no login."""
    return {"notifications_problem": desktop.problem(), "autostart": autostart.status()}


@app.post("/api/connections/computer/test", dependencies=PANEL_ACTION)
def api_test_computer() -> dict[str, Any]:
    ok, detail = desktop.send(
        "ReproMend", "Aviso de teste: é assim que os incidentes aparecem aqui."
    )
    return {"ok": ok, "message": f"Notificação de teste: {detail}"}
