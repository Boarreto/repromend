# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Servidor real do daemon e travas de rede para os testes do painel no navegador."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from playwright.sync_api import Page, Route

from repromend.daemon.orchestrator.loop import HealingOutcome
from repromend.daemon.storage import EventStore
from repromend.schemas.events import ErrorEvent, ExternalDiagnosis, StackFrame

# Qualquer destino fora de 127.0.0.1 (incluindo fontes do Google) é abortado pelo Playwright.
_EXTERNAL_URL_RE = re.compile(
    r"^(?!https?://127\.0\.0\.1(?::\d+)?(?:/|$)|data:|about:|blob:)",
    re.IGNORECASE,
)


class ApiDelayGate:
    """Segura rotas escolhidas na thread do uvicorn, sem travar a thread do Playwright."""

    def __init__(self, asgi_app: Any) -> None:
        self._app = asgi_app
        self._lock = threading.Lock()
        self._held_prefix: str | None = None
        self._override_prefix: str | None = None
        self._override_body: bytes | None = None
        self._release_event = threading.Event()
        self._release_event.set()
        self._intercepted_event = threading.Event()

    def hold(self, path_prefix: str) -> None:
        with self._lock:
            self._held_prefix = path_prefix
            self._release_event.clear()
            self._intercepted_event.clear()

    def override_json(self, path_prefix: str, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        with self._lock:
            self._override_prefix = path_prefix
            self._override_body = body

    def clear_override(self) -> None:
        with self._lock:
            self._override_prefix = None
            self._override_body = None

    def wait_intercepted(self, timeout: float = 10.0) -> bool:
        return self._intercepted_event.wait(timeout=timeout)

    def release(self) -> None:
        with self._lock:
            self._held_prefix = None
            self._release_event.set()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            path = str(scope.get("path", ""))
            with self._lock:
                prefix = self._held_prefix
                wait_ev = self._release_event
                override_prefix = self._override_prefix
                override_body = self._override_body
            if prefix and path.startswith(prefix):
                self._intercepted_event.set()
                await asyncio.to_thread(wait_ev.wait, 15.0)
            if override_prefix and override_body is not None and path.startswith(override_prefix):
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-type", b"application/json")],
                    }
                )
                await send({"type": "http.response.body", "body": override_body})
                return
        await self._app(scope, receive, send)


class _ReadyServer(uvicorn.Server):
    """Subclass de uvicorn.Server que sinaliza quando o socket já está aceitando conexões."""

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = threading.Event()

    def install_signal_handlers(self) -> None:
        # O servidor roda numa thread secundária; não pode mexer nos sinais do processo.
        return

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self.ready.set()


def _write_progress(store: EventStore, event_id: str, entries: list[dict[str, Any]]) -> None:
    path = store.progress_dir / f"{event_id}.jsonl"
    lines = [json.dumps(entry, ensure_ascii=False) for entry in entries]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# Correção fictícia do incidente inc-fix-01: uma linha trocada no meio de um arquivo maior.
DIFF_FILE = "app/modules/estoque/service.py"
DIFF_TEST = "tests/regressions/test_repro_cobertura.py"
DIFF_BEFORE = (
    "def calcular_cobertura(saldo: int, media: int) -> int:\n"
    + "".join(f"    passo_{n} = {n}\n" for n in range(1, 9))
    + "    return saldo // media\n"
)
DIFF_AFTER = DIFF_BEFORE.replace("saldo // media", "saldo // media if media else 0")


def _git_repo(repo_dir: Path) -> None:
    """Repositório de verdade, para o painel comparar a correção com o commit do erro."""
    source = repo_dir / DIFF_FILE
    source.parent.mkdir(parents=True)
    source.write_text(DIFF_BEFORE, encoding="utf-8", newline="\n")
    identity = ["-c", "user.name=teste", "-c", "user.email=teste@exemplo.test"]
    for command in (["init", "-q"], ["add", "."], [*identity, "commit", "-q", "-m", "base"]):
        subprocess.run(["git", "-C", str(repo_dir), *command], check=True, capture_output=True)


def _seed_incidents(store: EventStore) -> None:
    """Cria 14 incidentes fictícios cobrindo todos os desfechos e 3 páginas de atividade."""
    now = datetime.now(UTC)

    def ts(minutes_ago: int) -> str:
        return (now - timedelta(minutes=minutes_ago)).isoformat()

    incidents: list[
        tuple[ErrorEvent, list[dict[str, Any]], tuple[str | None, HealingOutcome] | None]
    ] = []

    # 10 incidentes corrigidos (2 recorrentes no mesmo ponto + 8 distintos) para o KPI
    # "Taxa de correção" mostrar dois dígitos ("10 de 12 que terminaram...").
    for i in range(1, 11):
        recurring = i <= 2
        func = "calcular_cobertura" if recurring else f"ajustar_saldo_{i}"
        file_path = (
            "app/modules/estoque/service.py"
            if i % 2 == 1
            else "app/modules/pedidos/pricing.py"
        )
        agent = "estoque-guardian" if i % 2 == 1 else "pedidos-guardian"
        exc_type = "ZeroDivisionError" if recurring else "ArithmeticError"
        base_min = 600 - i * 30
        incidents.append(
            (
                ErrorEvent(
                    event_id=f"inc-fix-{i:02d}",
                    timestamp=now - timedelta(minutes=base_min),
                    fingerprint=f"fp-fix-{func}",
                    exception_type=exc_type,
                    exception_message=f"falha de cálculo fictícia #{i}",
                    culprit_file=file_path,
                    culprit_function=func,
                    commit_sha="HEAD" if i == 1 else "a1b2c3d4e5f6",
                    environment="staging",
                    frames=[
                        StackFrame(
                            filename=file_path,
                            lineno=40 + i,
                            function=func,
                            code_line="return total / divisor",
                        )
                    ],
                ),
                [
                    {"at": ts(base_min), "step": "received", "agent": agent},
                    {"at": ts(base_min - 5), "step": "pr", "message": f"Rascunho #{i} salvo."},
                ],
                (
                    agent,
                    HealingOutcome(
                        status="fixed",
                        iterations_used=1,
                        root_cause="Divisor zerado sem verificação.",
                        learned_invariant="Checar divisor antes da divisão.",
                        repro_test_path=DIFF_TEST if i == 1 else None,
                        patches=(
                            {DIFF_TEST: "def test_media_zero(): ...\n", DIFF_FILE: DIFF_AFTER}
                            if i == 1
                            else {}
                        ),
                    ),
                ),
            )
        )

    # 2 incidentes sem correção ("Precisam de você").
    for i in range(1, 3):
        base_min = 180 - i * 25
        incidents.append(
            (
                ErrorEvent(
                    event_id=f"inc-fail-{i:02d}",
                    timestamp=now - timedelta(minutes=base_min),
                    fingerprint=f"fp-pedidos-keyerror-{i}",
                    exception_type="KeyError",
                    exception_message=f"'cliente_id' ausente no pedido fictício #{i}",
                    culprit_file="app/modules/pedidos/service.py",
                    culprit_function="fechar_pedido",
                    commit_sha="b2c3d4e5f6a1",
                    environment="staging",
                    frames=[
                        StackFrame(
                            filename="app/modules/pedidos/service.py",
                            lineno=88,
                            function="fechar_pedido",
                            code_line="cliente = dados['cliente_id']",
                        )
                    ],
                ),
                [
                    {"at": ts(base_min), "step": "received", "agent": "pedidos-guardian"},
                    {"at": ts(base_min - 2), "step": "repro_failed", "expected": "KeyError"},
                ],
                (
                    "pedidos-guardian",
                    HealingOutcome(
                        status="max_iterations_exceeded",
                        iterations_used=3,
                        last_stderr="AssertionError: não reproduziu",
                    ),
                ),
            )
        )

    # 1 incidente externo.
    incidents.append(
        (
            ErrorEvent(
                event_id="inc-ext-01",
                timestamp=now - timedelta(minutes=60),
                fingerprint="fp-externo-timeout",
                exception_type="TimeoutError",
                exception_message="tempo esgotado ao chamar gateway fictício de cobrança",
                culprit_file="app/modules/pedidos/gateway.py",
                culprit_function="cobrar",
                commit_sha="c3d4e5f6a1b2",
                environment="production",
                frames=[
                    StackFrame(
                        filename="app/modules/pedidos/gateway.py",
                        lineno=19,
                        function="cobrar",
                        code_line="return client.post(url, timeout=5)",
                    )
                ],
            ),
            [
                {"at": ts(60), "step": "received", "agent": "pedidos-guardian"},
                {
                    "at": ts(59),
                    "step": "triage",
                    "service": "gateway-ficticio",
                    "diagnosis": "Provedor externo não respondeu dentro do limite.",
                },
                {
                    "at": ts(58),
                    "step": "alert",
                    "sent": True,
                    "kind": "external",
                    "message": "Falha externa registrada.",
                },
            ],
            (
                "pedidos-guardian",
                HealingOutcome(
                    status="external",
                    iterations_used=0,
                    external=ExternalDiagnosis(
                        category="timeout",
                        service="gateway-ficticio",
                        diagnosis="Provedor externo não respondeu dentro do limite.",
                        action="Conferir o status do gateway antes de mexer no código.",
                        rule="timeout-externo",
                    ),
                ),
            ),
        )
    )

    # 1 incidente em andamento (4 passos -> total de 31 passos = 3 páginas em Atividade ao vivo).
    incidents.append(
        (
            ErrorEvent(
                event_id="inc-run-01",
                timestamp=now - timedelta(minutes=20),
                fingerprint="fp-estoque-valueerror",
                exception_type="ValueError",
                exception_message="quantidade negativa no ajuste de inventário",
                culprit_file="app/modules/estoque/validator.py",
                culprit_function="validar_lote",
                commit_sha="d4e5f6a1b2c3",
                environment="staging",
                frames=[
                    StackFrame(
                        filename="app/modules/estoque/validator.py",
                        lineno=15,
                        function="validar_lote",
                        code_line="raise ValueError('quantidade negativa')",
                    )
                ],
            ),
            [
                {"at": ts(20), "step": "received", "agent": "estoque-guardian"},
                {
                    "at": ts(19),
                    "step": "context_built",
                    "scope_files": ["app/modules/estoque/validator.py"],
                    "read_only": [],
                    "has_memory": False,
                    "model": "manual/teste",
                },
                {"at": ts(18), "step": "llm_request", "schema": "ReproTestProposal"},
                {"at": ts(17), "step": "llm_response", "schema": "ReproTestProposal"},
            ],
            None,
        )
    )

    for index, (event, progress_entries, outcome_pair) in enumerate(incidents):
        event_path = store.save_event(event)
        # Define mtime crescente para a ordem de list_incidents ser sempre determinística.
        mtime = (now - timedelta(minutes=(len(incidents) - index) * 5)).timestamp()
        os.utime(event_path, (mtime, mtime))
        _write_progress(store, event.event_id, progress_entries)
        if outcome_pair is not None:
            agent_name, outcome = outcome_pair
            store.save_outcome(event.event_id, agent_name, outcome)


@pytest.fixture(scope="session")
def panel_daemon(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[str, ApiDelayGate]]:
    """Sobe o daemon real via uvicorn numa thread, isolado em pasta temporária."""
    root = tmp_path_factory.mktemp("panel_daemon")
    state_dir = root / "state"
    repo_dir = root / "repo"
    repo_dir.mkdir(parents=True)
    scope_file = repo_dir / "agent-scope.yaml"
    scope_file.write_text(
        "version: 1\n"
        "agents:\n"
        "  - name: estoque-guardian\n"
        "    owner_paths: ['app/modules/estoque/**']\n"
        "    test_commands: {unit: 'pytest'}\n"
        "  - name: pedidos-guardian\n"
        "    owner_paths: ['app/modules/pedidos/**']\n"
        "    test_commands: {unit: 'pytest'}\n",
        encoding="utf-8",
    )

    _git_repo(repo_dir)

    mp = pytest.MonkeyPatch()
    # Garante que importar repromend.daemon.api nunca crie nem toque em um .repromend real.
    mp.setenv("REPROMEND_STATE_DIR", str(state_dir))
    mp.setenv("REPROMEND_REPO_PATH", str(repo_dir))
    mp.setenv("REPROMEND_SCOPE_FILE", str(scope_file))
    mp.setenv("REPROMEND_RESUME_ON_START", "false")
    mp.delenv("REPROMEND_TOKEN", raising=False)

    from repromend.daemon import alerts, api
    from repromend.daemon.cooldown import CooldownStore
    from repromend.daemon.settings import SettingsStore

    test_store = EventStore(state_dir)
    _seed_incidents(test_store)
    test_settings = SettingsStore(state_dir / "settings.json")
    test_cooldown = CooldownStore(state_dir / "state.db")

    mp.setattr(api, "STATE_DIR", state_dir)
    mp.setattr(api, "REPO_PATH", repo_dir)
    mp.setattr(api, "SCOPE_FILE", scope_file)
    mp.setattr(api, "RESUME_ON_START", False)
    mp.setattr(api, "event_store", test_store)
    mp.setattr(api, "cooldown_store", test_cooldown)
    mp.setattr(api, "settings", test_settings)
    mp.setattr(api, "_remove_sandbox_leftovers", lambda: None)
    mp.setattr(
        api,
        "_docker_status",
        lambda: {"ok": True, "version": "27.0.0-test", "sandbox_containers": 0},
    )
    alerts.use_lookup(test_settings.lookup_env)

    gate = ApiDelayGate(api.app)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(64)

    config = uvicorn.Config(
        gate,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
        lifespan="on",
    )
    server = _ReadyServer(config)
    thread = threading.Thread(
        target=server.run,
        kwargs={"sockets": [sock]},
        name="repromend-panel-test-server",
        daemon=True,
    )
    thread.start()
    if not server.ready.wait(timeout=15.0):
        server.should_exit = True
        thread.join(timeout=5.0)
        sock.close()
        mp.undo()
        raise RuntimeError("Servidor uvicorn de teste não iniciou dentro do prazo.")

    try:
        yield f"http://127.0.0.1:{port}", gate
    finally:
        gate.clear_override()
        gate.release()
        server.should_exit = True
        thread.join(timeout=10.0)
        sock.close()
        mp.undo()


@pytest.fixture
def panel_url(panel_daemon: tuple[str, ApiDelayGate]) -> str:
    return panel_daemon[0]


@pytest.fixture
def api_gate(panel_daemon: tuple[str, ApiDelayGate]) -> Iterator[ApiDelayGate]:
    gate = panel_daemon[1]
    gate.clear_override()
    gate.release()
    try:
        yield gate
    finally:
        gate.clear_override()
        gate.release()


@pytest.fixture
def panel_page(page: Page) -> Page:
    """Bloqueia qualquer requisição fora de 127.0.0.1 (inclusive Google Fonts)."""
    page.set_viewport_size({"width": 1440, "height": 900})

    def _abort_external(route: Route) -> None:
        route.abort("blockedbyclient")

    page.route(_EXTERNAL_URL_RE, _abort_external)
    return page
