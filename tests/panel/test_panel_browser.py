# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Testes do painel web (/ui) no navegador real com Playwright."""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import pytest
from playwright.sync_api import Browser, ConsoleMessage, Page, Route, expect

from repromend.daemon import api
from repromend.daemon.settings import FIELDS
from repromend.daemon.storage import EventStore
from repromend.schemas.events import ErrorEvent


class _ApiGate(Protocol):
    def hold(self, path_prefix: str) -> None: ...
    def override_json(self, path_prefix: str, payload: dict[str, Any]) -> None: ...
    def clear_override(self) -> None: ...
    def wait_intercepted(self, timeout: float = 10.0) -> bool: ...
    def release(self) -> None: ...


def test_ignored_scope_shows_recent_files_as_text(
    panel_page: Page, panel_url: str, api_gate: _ApiGate
) -> None:
    status = panel_page.request.get(f"{panel_url}/api/status").json()
    status["ignored_scope"] = {"total": 3, "files": ["shared/<b>report</b>.py", "other.py"]}
    api_gate.override_json("/api/status", status)
    try:
        panel_page.goto(f"{panel_url}/ui")
        warning = panel_page.locator("#ignored-scope")
        expect(warning).to_be_visible()
        expect(warning).to_contain_text("3 eventos")
        expect(warning).to_contain_text("owner_paths")
        expect(warning).to_contain_text("shared/<b>report</b>.py")
        expect(warning).to_contain_text("other.py")
        api_gate.clear_override()
        with panel_page.expect_response("**/api/ignored-scope") as cleared:
            warning.get_by_role("button", name="Limpar aviso").click()
        assert cleared.value.request.method == "DELETE"
        assert cleared.value.ok
        expect(warning).to_be_hidden()
    finally:
        api_gate.clear_override()


def test_delayed_api_shows_skeleton_and_activity_does_not_jump(
    panel_page: Page,
    panel_url: str,
    api_gate: _ApiGate,
) -> None:
    """Na segunda visita (1440x900), skeleton aparece e #activity não pula com o dashboard."""
    # Primeira visita: grava o formato do dashboard no localStorage.
    panel_page.goto(f"{panel_url}/ui")
    expect(panel_page.locator("#dash svg").first).to_be_visible()
    expect(panel_page.locator("#activity .feed li").first).to_be_visible()

    # Segunda visita com /api/incidents segurada pelo servidor para o skeleton aparecer de verdade.
    api_gate.hold("/api/incidents")
    try:
        panel_page.reload()
        assert api_gate.wait_intercepted(timeout=10.0), "Pedido de /api/incidents não chegou."

        expect(panel_page.locator("#dash .skel").first).to_be_visible()
        expect(panel_page.locator("#dash")).to_have_attribute("aria-busy", "true")
        expect(panel_page.locator("#status")).to_have_attribute("aria-busy", "false")
        expect(panel_page.locator("#activity")).to_have_attribute("aria-busy", "false")

        box_before = panel_page.locator("#activity").bounding_box()
        assert box_before is not None
        y_before = box_before["y"]
    finally:
        api_gate.release()

    expect(panel_page.locator("#dash")).to_have_attribute("aria-busy", "false")
    expect(panel_page.locator("#dash .skel")).to_have_count(0)
    expect(panel_page.locator("#dash svg").first).to_be_visible()
    # Aguarda os dois frames usados pelos gráficos SVG para ajustar a largura real.
    panel_page.evaluate(
        "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
    )

    box_after = panel_page.locator("#activity").bounding_box()
    assert box_after is not None
    y_after = box_after["y"]
    delta = abs(y_after - y_before)
    assert delta <= 2.0, (
        f"Topo de #activity mudou {delta:.2f}px (antes={y_before:.2f}, depois={y_after:.2f})."
    )


def test_delayed_api_hero_kpi_does_not_jump_without_finished_cycles(
    panel_page: Page,
    panel_url: str,
    api_gate: _ApiGate,
) -> None:
    """Mesmo sem ciclos terminados no período, #activity não deveria deslocar após o skeleton."""
    now_iso = datetime.now(UTC).isoformat()
    api_gate.override_json(
        "/api/incidents",
        {
            "incidents": [
                {
                    "event_id": "inc-only-pending",
                    "timestamp": now_iso,
                    "exception_type": "ValueError",
                    "exception_message": "erro fictício em andamento",
                    "culprit_file": "app/modules/estoque/validator.py",
                    "culprit_function": "validar_lote",
                    "agent": "estoque-guardian",
                    "status": "running",
                    "last_step": "received",
                    "updated_at": now_iso,
                }
            ]
        },
    )

    panel_page.goto(f"{panel_url}/ui")
    expect(panel_page.locator("#dash")).to_have_attribute("aria-busy", "false")
    expect(panel_page.locator("#dash svg").first).to_be_visible()

    api_gate.hold("/api/incidents")
    try:
        panel_page.reload()
        assert api_gate.wait_intercepted(timeout=10.0)
        expect(panel_page.locator("#dash")).to_have_attribute("aria-busy", "true")
        expect(panel_page.locator("#status")).to_have_attribute("aria-busy", "false")
        expect(panel_page.locator("#activity")).to_have_attribute("aria-busy", "false")
        box_before = panel_page.locator("#activity").bounding_box()
        assert box_before is not None
        y_before = box_before["y"]
    finally:
        api_gate.release()

    expect(panel_page.locator("#dash")).to_have_attribute("aria-busy", "false")
    expect(panel_page.locator("#dash svg").first).to_be_visible()
    panel_page.evaluate(
        "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
    )
    box_after = panel_page.locator("#activity").bounding_box()
    assert box_after is not None
    assert abs(box_after["y"] - y_before) <= 2.0


def test_reload_preserves_screen_incident_and_connector(
    panel_page: Page,
    panel_url: str,
) -> None:
    """F5 mantém a tela atual, o incidente selecionado e o conector aberto."""
    panel_page.goto(f"{panel_url}/ui")
    expect(panel_page.locator("#dash svg").first).to_be_visible()

    panel_page.locator("#tab-incidents").click()
    expect(panel_page.locator("#incidents")).to_be_visible()
    expect(panel_page.locator("#list .item")).to_have_count(14)

    panel_page.locator("#list .item", has_text="KeyError").first.click()
    expect(panel_page).to_have_url(re.compile(r"#incidents/inc-fail-02$"))
    expect(panel_page.locator("#detail")).to_contain_text("inc-fail-02")
    expect(panel_page.locator("#detail")).to_contain_text("KeyError")

    panel_page.reload()
    expect(panel_page).to_have_url(re.compile(r"#incidents/inc-fail-02$"))
    expect(panel_page.locator("#tab-incidents")).to_have_attribute("aria-selected", "true")
    expect(panel_page.locator("#incidents")).to_be_visible()
    expect(panel_page.locator("#detail")).to_contain_text("inc-fail-02")
    expect(panel_page.locator("#detail")).to_contain_text("KeyError")

    panel_page.locator("#tab-connections").click()
    expect(panel_page.locator("#connections")).to_be_visible()
    github_btn = panel_page.locator('.conn-nav [data-conn="github"]')
    expect(github_btn).to_be_visible()
    github_btn.click()
    expect(panel_page).to_have_url(re.compile(r"#connections/github$"))
    expect(github_btn).to_have_attribute("aria-selected", "true")

    panel_page.reload()
    expect(panel_page).to_have_url(re.compile(r"#connections/github$"))
    expect(panel_page.locator("#tab-connections")).to_have_attribute("aria-selected", "true")
    expect(panel_page.locator("#connections")).to_be_visible()
    expect(panel_page.locator('.conn-nav [data-conn="github"]')).to_have_attribute(
        "aria-selected", "true"
    )


def test_browser_back_button_returns_to_previous_screen(
    panel_page: Page,
    panel_url: str,
) -> None:
    """O botão voltar do navegador retorna para a tela anterior."""
    panel_page.goto(f"{panel_url}/ui")
    expect(panel_page.locator("#view-title")).to_have_text("Início")
    expect(panel_page.locator("#home")).to_be_visible()

    panel_page.locator("#tab-incidents").click()
    expect(panel_page.locator("#view-title")).to_have_text("Incidentes")
    expect(panel_page.locator("#incidents")).to_be_visible()

    panel_page.locator("#tab-connections").click()
    expect(panel_page.locator("#view-title")).to_have_text("Conexões")
    expect(panel_page.locator("#connections")).to_be_visible()

    panel_page.go_back()
    expect(panel_page.locator("#view-title")).to_have_text("Incidentes")
    expect(panel_page.locator("#tab-incidents")).to_have_attribute("aria-selected", "true")
    expect(panel_page.locator("#incidents")).to_be_visible()

    panel_page.go_back()
    expect(panel_page.locator("#view-title")).to_have_text("Início")
    expect(panel_page.locator("#tab-home")).to_have_attribute("aria-selected", "true")
    expect(panel_page.locator("#home")).to_be_visible()


def test_query_incident_opens_target_incident(
    panel_page: Page,
    panel_url: str,
) -> None:
    """Link com ?incident=<id> abre diretamente o incidente pedido."""
    panel_page.goto(f"{panel_url}/ui?incident=inc-ext-01")
    expect(panel_page.locator("#tab-incidents")).to_have_attribute("aria-selected", "true")
    expect(panel_page.locator("#incidents")).to_be_visible()
    expect(panel_page.locator("#home")).to_be_hidden()
    expect(panel_page.locator("#detail")).to_contain_text("inc-ext-01")
    expect(panel_page.locator("#detail")).to_contain_text("TimeoutError")


@pytest.mark.parametrize("width", [890, 390])
def test_long_sandbox_command_fits_incident_detail(
    panel_page: Page, panel_url: str, api_gate: _ApiGate, width: int
) -> None:
    """Um caminho sem espaços deve quebrar a linha sem alargar o detalhe."""
    path = "/api/incidents/inc-fix-01"
    detail = panel_page.request.get(panel_url + path).json()
    command = "pytest -q tests/test_" + "regression_" * 14 + "case.py"
    detail["progress"].append(
        {
            "at": detail["progress"][-1]["at"],
            "step": "sandbox_finished",
            "phase": "green",
            "success": True,
            "executions": [{"command": command, "exit_code": 0, "duration_seconds": 1}],
        }
    )
    api_gate.override_json(path, detail)
    panel_page.set_viewport_size({"width": width, "height": 800})
    panel_page.goto(f"{panel_url}/ui#incidents/inc-fix-01")
    pane = panel_page.locator("#detail")
    cmd = pane.locator(".exec .cmd")
    expect(cmd).to_have_text(command)
    expect(cmd).to_be_visible()
    assert pane.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert cmd.evaluate("el => el.getClientRects().length > 1")


def test_invalid_hash_opens_home_without_console_errors(
    panel_page: Page,
    panel_url: str,
) -> None:
    """Um hash inválido cai no Início sem erros no console nem exceções de página."""
    page_errors: list[str] = []
    console_errors: list[str] = []

    def _on_console(msg: ConsoleMessage) -> None:
        if msg.type != "error":
            return
        url = (msg.location or {}).get("url") or ""
        # O bloqueio intencional de fontes externas gera ERR_BLOCKED_BY_CLIENT no Chromium.
        if url and not url.startswith(panel_url) and "ERR_BLOCKED_BY_CLIENT" in msg.text:
            return
        console_errors.append(f"{msg.text} ({url})")

    panel_page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    panel_page.on("console", _on_console)

    panel_page.goto(f"{panel_url}/ui#tela-invalida/nao-existe")
    expect(panel_page.locator("#view-title")).to_have_text("Início")
    expect(panel_page.locator("#tab-home")).to_have_attribute("aria-selected", "true")
    expect(panel_page.locator("#home")).to_be_visible()
    expect(panel_page.locator("#dash svg").first).to_be_visible()
    expect(panel_page.locator("#activity .feed li").first).to_be_visible()

    assert page_errors == [], f"Exceções no navegador: {page_errors}"
    assert console_errors == [], f"Erros no console: {console_errors}"


def test_api_offline_shows_daemon_message_without_leftover_skeletons(
    panel_page: Page,
    panel_url: str,
) -> None:
    """Com a API fora do ar, o painel avisa e limpa todos os skeletons."""

    def _fail_api(route: Route) -> None:
        route.abort("connectionrefused")

    panel_page.route(f"{panel_url}/api/**", _fail_api)

    panel_page.goto(f"{panel_url}/ui")
    expect(panel_page.locator("#live-text")).to_have_text("Daemon fora do ar")
    expect(panel_page.locator("#dash")).to_contain_text("Sem resposta do daemon.")
    expect(panel_page.locator("#activity")).to_contain_text("Sem resposta do daemon.")
    expect(panel_page.locator("#home .skel")).to_have_count(0)
    expect(panel_page.locator("#meta .skel")).to_have_count(0)

    panel_page.goto(f"{panel_url}/ui#incidents")
    expect(panel_page.locator("#list")).to_contain_text("Sem resposta do daemon.")
    expect(panel_page.locator("#incidents .skel")).to_have_count(0)


def test_load_more_and_filter_older_incidents(
    panel_page: Page, panel_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = EventStore(tmp_path / "state")
    for i in range(501):
        path = store.save_event(
            ErrorEvent(
                event_id=f"evt-{i}",
                fingerprint=f"fp-{i}",
                timestamp=datetime(2026, 1, 1 if i == 0 else 3, 12, tzinfo=UTC),
                exception_type="OldError" if i == 0 else "NewError",
                exception_message="falha",
                culprit_file="app.py",
                culprit_function="run",
                frames=[],
            )
        )
        os.utime(path, (1700000000 + i, 1700000000 + i))
    monkeypatch.setattr(api, "event_store", store)
    panel_page.goto(f"{panel_url}/ui")
    panel_page.locator("#tab-incidents").click()
    items = panel_page.locator("#list .item")
    more = panel_page.get_by_role("button", name="Carregar mais")
    # A primeira leitura de 501 arquivos recém-criados passa de 5 s numa máquina ocupada.
    expect(items).to_have_count(200, timeout=20_000)
    expect(more).to_be_visible()
    more.click()
    expect(items).to_have_count(400)
    more.click()
    expect(items).to_have_count(501)
    panel_page.evaluate("() => refresh()")
    expect(items).to_have_count(501)
    expect(items.last).to_have_attribute("data-event-id", "evt-0")
    expect(more).to_have_count(0)

    chips = panel_page.locator("#filters")
    chips.get_by_text("Precisam de você").click()
    expect(chips.get_by_text("Precisam de você")).to_have_attribute("aria-pressed", "true")
    chips.get_by_text("Todos").click()
    expect(items).to_have_count(501)

    # Com uma atualização em andamento, o pedido do filtro só sai no ciclo seguinte.
    with panel_page.expect_response(lambda r: "since=" in r.url):
        panel_page.evaluate("() => openIncidents({day: {key: '2026-1-1', label: '01/01'}})")
    expect(items).to_have_count(1)
    expect(items.first).to_contain_text("OldError")
    assert panel_page.evaluate("() => incidentDays.has('2026-01-03')")
    panel_page.evaluate("() => openIncidents()")
    expect(items).to_have_count(200)

    panel_page.locator("#filter-q").fill("OldError")
    expect(items).to_have_count(1)
    expect(items.first).to_contain_text("OldError")
    panel_page.locator("#filter-q").clear()
    expect(items).to_have_count(200)
    panel_page.locator("#filter-to").fill("2026-01-02")
    expect(items).to_have_count(1)
    expect(items.first).to_contain_text("OldError")
    assert panel_page.evaluate("() => incidentDays.has('2026-01-03')")
    panel_page.locator("#filter-from").fill("2026-01-03")
    expect(items).to_have_count(0)
    expect(panel_page.locator("#list")).to_contain_text("Nenhum incidente com este filtro.")


def test_search_keeps_the_selected_incident_when_it_still_matches(
    panel_page: Page, panel_url: str
) -> None:
    panel_page.goto(f"{panel_url}/ui#incidents/inc-fix-01")
    selected = panel_page.locator("#list .item.selected")
    expect(selected).to_have_attribute("data-event-id", "inc-fix-01")
    panel_page.locator("#filter-q").fill("ZeroDivisionError")
    expect(panel_page.locator("#list .item")).to_have_count(2)
    expect(selected).to_have_attribute("data-event-id", "inc-fix-01")


def test_filters_and_activity_pagination_work(
    panel_page: Page,
    panel_url: str,
) -> None:
    """Paginação de 'Atividade ao vivo' e filtros de incidentes funcionam de ponta a ponta."""
    panel_page.goto(f"{panel_url}/ui")
    expect(panel_page.locator("#activity .feed li")).to_have_count(15)
    expect(panel_page.locator("#activity .pager")).to_contain_text("página 1 de 3")
    first_page_top = panel_page.locator("#activity .feed li").first.inner_text()

    panel_page.get_by_role("button", name="Mais antigos ›").click()
    expect(panel_page.locator("#activity .pager")).to_contain_text("página 2 de 3")
    expect(panel_page.locator("#activity .feed li")).to_have_count(15)
    second_page_top = panel_page.locator("#activity .feed li").first.inner_text()
    assert second_page_top != first_page_top

    panel_page.get_by_role("button", name="Mais antigos ›").click()
    expect(panel_page.locator("#activity .pager")).to_contain_text("página 3 de 3")
    expect(panel_page.locator("#activity .feed li")).to_have_count(1)

    panel_page.get_by_role("button", name="Voltar ao ao vivo").click()
    expect(panel_page.locator("#activity .pager")).to_contain_text("página 1 de 3")
    expect(panel_page.locator("#activity .feed li")).to_have_count(15)

    panel_page.locator("#tab-incidents").click()
    expect(panel_page.locator("#list .item")).to_have_count(14)

    filters = panel_page.locator("#filters button.chip")
    filters.filter(has_text="Precisam de você").click()
    expect(filters.filter(has_text="Precisam de você")).to_have_attribute("aria-pressed", "true")
    expect(panel_page.locator("#list .item")).to_have_count(2)
    expect(panel_page.locator("#list .item").first).to_contain_text("KeyError")

    filters.filter(has_text="Corrigidos").click()
    expect(filters.filter(has_text="Corrigidos")).to_have_attribute("aria-pressed", "true")
    expect(panel_page.locator("#list .item")).to_have_count(10)

    filters.filter(has_text="Externos").click()
    expect(filters.filter(has_text="Externos")).to_have_attribute("aria-pressed", "true")
    expect(panel_page.locator("#list .item")).to_have_count(1)
    expect(panel_page.locator("#list .item").first).to_contain_text("TimeoutError")

    filters.filter(has_text="Em andamento").click()
    expect(filters.filter(has_text="Em andamento")).to_have_attribute("aria-pressed", "true")
    expect(panel_page.locator("#list .item")).to_have_count(1)
    expect(panel_page.locator("#list .item").first).to_contain_text("ValueError")

    filters.filter(has_text="Todos").click()
    expect(filters.filter(has_text="Todos")).to_have_attribute("aria-pressed", "true")
    expect(panel_page.locator("#list .item")).to_have_count(14)


def test_light_and_dark_themes_persist_after_reload(
    panel_page: Page,
    panel_url: str,
) -> None:
    """Os temas claro e escuro continuam aplicados depois do F5."""
    panel_page.goto(f"{panel_url}/ui")
    expect(panel_page.locator("html")).to_have_attribute("data-theme", "dark")

    light_btn = panel_page.locator('#theme [data-theme-value="light"]')
    dark_btn = panel_page.locator('#theme [data-theme-value="dark"]')

    light_btn.click()
    expect(panel_page.locator("html")).to_have_attribute("data-theme", "light")
    expect(light_btn).to_have_attribute("aria-checked", "true")

    panel_page.reload()
    expect(panel_page.locator("html")).to_have_attribute("data-theme", "light")
    expect(light_btn).to_have_attribute("aria-checked", "true")

    dark_btn.click()
    expect(panel_page.locator("html")).to_have_attribute("data-theme", "dark")
    expect(dark_btn).to_have_attribute("aria-checked", "true")

    panel_page.reload()
    expect(panel_page.locator("html")).to_have_attribute("data-theme", "dark")
    expect(dark_btn).to_have_attribute("aria-checked", "true")


def test_provider_icons_render_across_provider_menu_model_list_and_switcher(
    panel_page: Page,
    panel_url: str,
) -> None:
    """Ícones dos provedores aparecem no menu Provedor, na lista de modelos e no seletor do topo."""
    panel_page.goto(f"{panel_url}/ui#connections/llm")

    # Menu Provedor (Adicionar modelo): gatilho inicial + todas as 6 opções + troca do ícone.
    provider_btn = panel_page.locator("#new-provider")
    expect(
        provider_btn.locator('.choice-icon .provider-icon[data-provider="gemini"]')
    ).to_be_visible()

    provider_btn.click()
    provider_menu = panel_page.locator("#new-provider-menu")
    expect(provider_menu).to_be_visible()
    expected = [
        ("gemini", "gemini"),
        ("anthropic", "anthropic"),
        ("openai", "openai"),
        ("ollama_chat", "ollama_chat"),
        ("", "other"),
        ("manual", "manual"),
    ]
    for value, icon_key in expected:
        option = provider_menu.locator(f'.bot-option[data-value="{value}"]')
        expect(
            option.locator(f'.bot-opt-icon .provider-icon[data-provider="{icon_key}"]')
        ).to_be_visible()

    provider_menu.locator('.bot-option[data-value="anthropic"]').click()
    expect(
        provider_btn.locator('.choice-icon .provider-icon[data-provider="anthropic"]')
    ).to_be_visible()

    # Lista de modelos salvos: cada linha mostra o ícone do seu provedor.
    expect(panel_page.locator("#model-list li .model-badge .provider-icon").first).to_be_visible()

    # Seletor rápido do topo: gatilho com ícone do modelo ativo e opções com ícones + "add".
    switch_btn = panel_page.locator("#model-switch")
    expect(switch_btn.locator(".choice-icon .provider-icon")).to_be_visible()
    switch_btn.click()
    switch_menu = panel_page.locator("#model-switch-menu")
    expect(switch_menu).to_be_visible()
    expect(switch_menu.locator(".bot-option .bot-opt-icon .provider-icon").first).to_be_visible()
    expect(
        switch_menu.locator('.bot-option[data-value=""] .provider-icon[data-provider="add"]')
    ).to_be_visible()


def test_diff_opens_line_by_line_and_survives_refresh(panel_page: Page, panel_url: str) -> None:
    """ "Ver diff" mostra só as linhas mudadas, numeradas, e não fecha quando a tela atualiza."""
    panel_page.goto(f"{panel_url}/ui#incidents/inc-fix-01")
    button = panel_page.get_by_role("button", name="Ver diff")
    expect(button).to_have_attribute("aria-expanded", "false")
    expect(panel_page.locator("#diff")).to_have_count(0)

    button.click()
    source = panel_page.locator("#diff .diff-file").first
    expect(source).to_contain_text("app/modules/estoque/service.py")
    expect(source.locator(".diff-del")).to_have_text(["10−    return saldo // media"])
    expect(source.locator(".diff-add")).to_have_text(
        ["10+    return saldo // media if media else 0"]
    )
    expect(source.locator(".diff-gap")).to_contain_text("6 linhas iguais")
    expect(panel_page.locator("#diff .diff-file").last).to_contain_text("teste de regressão")

    panel_page.evaluate("refresh()")
    expect(panel_page.locator("#diff .diff-add").first).to_be_visible()
    panel_page.get_by_role("button", name="Fechar diff").click()
    expect(panel_page.locator("#diff")).to_have_count(0)


def test_no_diff_button_without_a_fix(panel_page: Page, panel_url: str) -> None:
    panel_page.goto(f"{panel_url}/ui#incidents/inc-fail-01")
    expect(panel_page.locator("#detail")).to_contain_text("inc-fail-01")
    expect(panel_page.get_by_role("button", name="Ver diff")).to_have_count(0)


def test_incident_search_and_date_filters_and_guardians_card(
    panel_page: Page,
    panel_url: str,
) -> None:
    """Busca por texto, filtro de datas em Incidentes e card de guardiões no Início."""
    panel_page.goto(f"{panel_url}/ui")
    expect(panel_page.locator("#guardians")).to_be_visible()
    expect(panel_page.locator("#guardians")).to_contain_text("estoque-guardian")

    panel_page.locator("#tab-incidents").click()
    expect(panel_page.locator("#list .item")).to_have_count(14)

    panel_page.locator("#filter-q").fill("TimeoutError")
    expect(panel_page.locator("#list .item")).to_have_count(1)
    expect(panel_page.locator("#list .item").first).to_contain_text("TimeoutError")

    panel_page.locator("#filter-clear").click()
    expect(panel_page.locator("#list .item")).to_have_count(14)

    panel_page.locator("#filter-from").fill("2099-01-01")
    expect(panel_page.locator("#list .item")).to_have_count(0)
    expect(panel_page.locator("#list")).to_contain_text("Nenhum incidente com este filtro.")

    panel_page.locator("#filter-clear").click()
    expect(panel_page.locator("#list .item")).to_have_count(14)


def test_all_counted_cooldowns_can_be_released(panel_page: Page, panel_url: str) -> None:
    from repromend.daemon import api

    fingerprints = [f"panel-cooldown-{i:02d}" for i in range(12)]
    for fingerprint in fingerprints:
        api.cooldown_store.should_process(fingerprint, "estoque-guardian", 20)
    try:
        panel_page.goto(f"{panel_url}/ui")
        box = panel_page.locator("#cooldowns-box")
        expect(box.get_by_role("heading")).to_have_text("Deduplicação (Cooldown · 12)")
        rows = box.locator(".feed li")
        expect(rows).to_have_count(12)
        assert box.locator(".feed").evaluate("list => list.scrollHeight > list.clientHeight")
        last = rows.last
        fingerprint = last.locator("code").inner_text()
        last.get_by_role("button", name="Liberar").click()
        expect(box.get_by_role("heading")).to_have_text("Deduplicação (Cooldown · 11)")
        expect(rows).to_have_count(11)
        expect(box).not_to_contain_text(fingerprint)
        response = panel_page.request.get(f"{panel_url}/api/cooldowns")
        assert {entry["fingerprint"] for entry in response.json()["cooldowns"]} == (
            set(fingerprints) - {fingerprint}
        )
    finally:
        for fingerprint in fingerprints:
            api.cooldown_store.clear(fingerprint)


def test_clearing_all_cooldowns_requires_confirmation(panel_page: Page, panel_url: str) -> None:
    """Cancelar e Escape mantêm os cooldowns. Só a confirmação envia DELETE."""
    fingerprints = ["panel-clear-a", "panel-clear-b"]
    for fingerprint in fingerprints:
        api.cooldown_store.should_process(fingerprint, "estoque-guardian", 20)
    try:
        panel_page.goto(f"{panel_url}/ui")
        box = panel_page.locator("#cooldowns-box")
        expect(box.get_by_role("heading")).to_have_text("Deduplicação (Cooldown · 2)")
        deletes: list[str] = []
        panel_page.on(
            "request",
            lambda req: deletes.append(req.url) if req.method == "DELETE" else None,
        )

        clear_all = box.get_by_role("button", name="Limpar todos")
        clear_all.click()
        dialog = panel_page.get_by_role("dialog", name="Limpar todos os cooldowns?")
        expect(dialog).to_be_visible()
        expect(dialog.get_by_role("button", name="Cancelar")).to_be_focused()

        panel_page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(clear_all).to_be_focused()
        expect(box.get_by_role("heading")).to_have_text("Deduplicação (Cooldown · 2)")

        clear_all.click()
        dialog.get_by_role("button", name="Cancelar").click()
        expect(dialog).to_be_hidden()
        expect(box.get_by_role("heading")).to_have_text("Deduplicação (Cooldown · 2)")
        assert not deletes

        clear_all.click()
        dialog.get_by_role("button", name="Limpar todos").click()
        expect(box).to_have_count(0)
        assert deletes == [f"{panel_url}/api/cooldowns"]
        response = panel_page.request.get(f"{panel_url}/api/cooldowns")
        remaining = {entry["fingerprint"] for entry in response.json()["cooldowns"]}
        assert not remaining.intersection(fingerprints)
    finally:
        for fingerprint in fingerprints:
            api.cooldown_store.clear(fingerprint)


def test_guardian_memory_crud_and_patch_button(
    panel_page: Page,
    panel_url: str,
) -> None:
    """Invariantes podem ser adicionados e removidos no Início; incidente corrigido expõe .patch."""
    panel_page.goto(f"{panel_url}/ui")
    card = panel_page.locator('#guardians .guardian-item[data-agent="estoque-guardian"]')
    expect(card).to_be_visible()

    card.locator("form.memory-form input").fill("Validar divisor antes da divisão.")
    card.locator("form.memory-form button").click()
    expect(card).to_contain_text("Validar divisor antes da divisão.")

    card.locator(".memory-del").first.click()
    panel_page.get_by_role("dialog", name="Remover invariante?").get_by_role(
        "button", name="Remover"
    ).click()
    expect(card).not_to_contain_text("Validar divisor antes da divisão.")

    panel_page.goto(f"{panel_url}/ui#incidents/inc-fix-01")
    expect(panel_page.get_by_role("button", name="Baixar .patch")).to_be_visible()


def test_guardian_memory_removal_requires_confirmation(
    panel_page: Page,
    panel_url: str,
) -> None:
    """Cancelar e Escape mantêm a memória. Só a confirmação envia DELETE."""
    panel_page.goto(f"{panel_url}/ui")
    card = panel_page.locator('#guardians .guardian-item[data-agent="estoque-guardian"]')
    deletes: list[str] = []
    panel_page.on(
        "request",
        lambda req: deletes.append(req.url) if req.method == "DELETE" else None,
    )
    note = "Confirmar antes de remover a memória."
    card.locator("form.memory-form input").fill(note)
    card.locator("form.memory-form button").click()

    remove = card.get_by_role("button", name="Remover invariante 1 de estoque-guardian")
    remove.focus()
    panel_page.keyboard.press("Enter")
    dialog = panel_page.get_by_role("dialog", name="Remover invariante?")
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text(note)
    cancel = dialog.get_by_role("button", name="Cancelar")
    expect(cancel).to_be_focused()

    panel_page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(remove).to_be_focused()
    expect(card).to_contain_text(note)

    remove.click()
    dialog.get_by_role("button", name="Cancelar").click()
    expect(dialog).to_be_hidden()
    expect(remove).to_be_focused()
    expect(card).to_contain_text(note)

    assert not deletes
    remove.press("Enter")
    expect(cancel).to_be_focused()
    panel_page.keyboard.press("Tab")
    expect(dialog.get_by_role("button", name="Remover")).to_be_focused()
    panel_page.keyboard.press("Enter")
    expect(card).not_to_contain_text(note)
    assert deletes == [f"{panel_url}/api/agents/estoque-guardian/memory/0"]


def test_guardian_memory_removal_keeps_keyboard_focus(
    panel_page: Page,
    panel_url: str,
) -> None:
    """Remover invariante foca a próxima remoção; sem notas, foca o campo de adicionar."""
    panel_page.goto(f"{panel_url}/ui")
    card = panel_page.locator('#guardians .guardian-item[data-agent="estoque-guardian"]')
    expect(card).to_be_visible()
    for note in ("Primeira invariante.", "Segunda invariante."):
        card.locator("form.memory-form input").fill(note)
        card.locator("form.memory-form button").click()
        expect(card).to_contain_text(note)

    first = card.get_by_role("button", name="Remover invariante 1 de estoque-guardian")
    first.focus()
    panel_page.keyboard.press("Enter")
    dialog = panel_page.get_by_role("dialog", name="Remover invariante?")
    dialog.get_by_role("button", name="Remover").click()
    expect(card).not_to_contain_text("Primeira invariante.")
    remaining = card.get_by_role("button", name="Remover invariante 1 de estoque-guardian")
    expect(remaining).to_be_focused()

    panel_page.keyboard.press("Enter")
    dialog.get_by_role("button", name="Remover").click()
    expect(card).not_to_contain_text("Segunda invariante.")
    expect(card.locator("form.memory-form input")).to_be_focused()


def test_custom_calendar_and_scroll_preservation_across_refresh(
    panel_page: Page,
    panel_url: str,
) -> None:
    """Calendário próprio segue o tema e rolagem em #detail/<pre> não volta no refresh."""
    panel_page.goto(f"{panel_url}/ui#incidents/inc-fix-01")
    expect(panel_page.locator("#filter-from")).to_have_attribute("type", "text")

    panel_page.locator('.date-btn[data-cal-for="filter-from"]').click()
    cal = panel_page.locator("#cal-popover")
    expect(cal).to_be_visible()
    expect(cal.locator(".cal-day")).to_have_count(42)
    cal.get_by_role("button", name="Hoje").click()
    expect(cal).to_be_hidden()
    expect(panel_page.locator("#filter-from")).not_to_have_value("")

    panel_page.locator("#filter-clear").click()
    expect(panel_page.locator("#filter-from")).to_have_value("")

    # Abre stack trace e verifica que rolar #detail não reseta após múltiplos refresh().
    panel_page.locator("#detail summary", has_text="stack trace").click()
    panel_page.evaluate("() => { const d = document.getElementById('detail'); d.scrollTop = 180; }")
    before_scroll = panel_page.evaluate("() => document.getElementById('detail').scrollTop")
    if before_scroll > 0:
        panel_page.evaluate("async () => { await refresh(); await refresh(); }")
        after_scroll = panel_page.evaluate("() => document.getElementById('detail').scrollTop")
        assert after_scroll == before_scroll


def test_live_flow_arrows_markers_and_security_card(
    panel_page: Page,
    panel_url: str,
) -> None:
    """Início exibe monitor ao vivo + verificações de segurança; Incidentes exibe setas de fluxo."""
    panel_page.goto(f"{panel_url}/ui")
    expect(panel_page.locator("#live-monitor")).to_be_visible()
    expect(panel_page.locator("#live-monitor .live-pill")).to_have_count(1)
    expect(panel_page.locator("#live-monitor")).to_contain_text("ValueError")

    expect(panel_page.locator("#security")).to_be_visible()
    expect(panel_page.locator("#security .sec-item").first).to_be_visible()

    # Clicar no marcador ao vivo abre direto o incidente em andamento com setas e marcador AGORA.
    panel_page.locator("#live-monitor .live-pill").first.click()
    expect(panel_page.locator("#cycle-card .flow-arrow")).to_have_count(4)
    # O incidente semeado está sem progresso há 17 min (o painel considera parado aos 3).
    expect(panel_page.locator("#flow-live-status")).to_contain_text("Sem atualização em RED")
    expect(panel_page.locator("#detail .timeline.connected .tl-now")).to_be_visible()


def test_marker_legends_and_scope_simulator(
    panel_page: Page,
    panel_url: str,
) -> None:
    """Legendas de marcadores abrem no Ao Vivo, no Ciclo e no Calendário; simulador funciona."""
    panel_page.goto(f"{panel_url}/ui")
    panel_page.locator("#live-legend-btn").click()
    expect(panel_page.locator("#live-marker-guide")).to_be_visible()
    expect(panel_page.locator("#live-marker-guide")).to_contain_text("Correndo ok")

    # Simulador de escopo & triagem (0 tokens)
    panel_page.locator("#sim-toggle").click()
    expect(panel_page.locator("#sim-box")).to_be_visible()
    panel_page.locator("#sim-box").get_by_role("button", name="Testar bloqueio traversal").click()
    expect(panel_page.locator("#sim-result")).to_contain_text("Bloqueado")

    # Legenda de marcadores do Ciclo e do Calendário em Incidentes
    panel_page.locator("#tab-incidents").click()
    panel_page.locator("#cycle-legend-btn").click()
    expect(panel_page.locator("#cycle-marker-guide")).to_be_visible()
    expect(panel_page.locator("#cycle-marker-guide")).to_contain_text("Seta de direção")

    panel_page.locator('.date-btn[data-cal-for="filter-from"]').click()
    expect(panel_page.locator("#cal-popover .cal-legend")).to_contain_text("Com incidente")


def test_incident_list_is_keyboard_accessible_and_keeps_focus(
    panel_page: Page, panel_url: str
) -> None:
    """Cada incidente é um botão: Enter/Espaço abre e o foco sobrevive ao refresh."""
    panel_page.goto(f"{panel_url}/ui#incidents")
    items = panel_page.locator("#list button.item")
    expect(items).to_have_count(14)
    expect(items.first).to_have_attribute("aria-current", "true")

    second = items.nth(1)
    second_id = second.get_attribute("data-event-id")
    assert second_id
    second.focus()
    expect(second).to_be_focused()
    panel_page.keyboard.press("Enter")
    expect(panel_page).to_have_url(re.compile(rf"#incidents/{second_id}$"))
    expect(panel_page.locator(f'#list button.item[data-event-id="{second_id}"]')).to_have_attribute(
        "aria-current", "true"
    )

    # A lista é refeita a cada 2 s; o foco tem que continuar no mesmo incidente.
    panel_page.wait_for_timeout(2600)
    focused_id = panel_page.evaluate("document.activeElement?.dataset?.eventId")
    assert focused_id == second_id

    third = items.nth(2)
    third_id = third.get_attribute("data-event-id")
    assert third_id
    third.focus()
    panel_page.keyboard.press("Space")
    expect(panel_page).to_have_url(re.compile(rf"#incidents/{third_id}$"))


def test_calendar_keyboard(panel_page: Page, panel_url: str) -> None:
    panel_page.goto(f"{panel_url}/ui#incidents")
    field = panel_page.locator("#filter-from")
    field.click()
    expect(field).to_be_focused()
    field.press("Escape")
    field.fill("31/01/2024")
    field.press("Tab")
    panel_page.locator('[data-cal-for="filter-from"]').press("Enter")
    expect(panel_page.locator('.cal-day[tabindex="0"]')).to_have_count(1)
    for key, expected in [
        ("PageDown", "2024-02-29"),
        ("ArrowRight", "2024-03-01"),
        ("ArrowUp", "2024-02-23"),
        ("ArrowLeft", "2024-02-22"),
        ("ArrowDown", "2024-02-29"),
        ("PageUp", "2024-01-29"),
    ]:
        panel_page.keyboard.press(key)
        expect(panel_page.locator(".cal-day:focus")).to_have_attribute("data-ymd", expected)
    panel_page.keyboard.press("Enter")
    expect(field).to_have_value("29/01/2024")
    expect(panel_page.locator(".cal-day:focus")).to_have_attribute("data-ymd", "2024-01-29")
    panel_page.keyboard.press("Escape")
    expect(field).to_be_focused()
    field.press("ArrowDown")
    expect(panel_page.locator(".cal-day:focus")).to_have_attribute("data-ymd", "2024-01-29")
    panel_page.keyboard.press("Escape")
    expect(field).to_be_focused()


def test_calendar_repeat_month_navigation(panel_page: Page, panel_url: str) -> None:
    panel_page.goto(f"{panel_url}/ui#incidents")
    field = panel_page.locator("#filter-from")
    field.fill("15/03/2024")
    field.press("ArrowDown")
    previous = panel_page.locator(".cal-nav button").first
    previous.focus()
    panel_page.keyboard.press("Enter")
    panel_page.keyboard.press("Enter")
    expect(previous).to_be_focused()
    expect(panel_page.locator(".cal-day:not(.out)").first).to_have_attribute(
        "data-ymd", "2024-01-01"
    )
    expect(field).to_have_value("15/03/2024")


def test_calendar_stays_open_after_clicking_a_day(panel_page: Page, panel_url: str) -> None:
    panel_page.goto(f"{panel_url}/ui#incidents")
    field = panel_page.locator("#filter-from")
    field.fill("15/03/2024")
    field.press("Tab")
    toggle = panel_page.locator('[data-cal-for="filter-from"]')
    toggle.click()
    cal = panel_page.locator("#cal-popover")

    cal.locator('.cal-day[data-ymd="2024-03-20"]').click()
    expect(cal).to_be_visible()
    expect(field).to_have_value("20/03/2024")
    expect(cal.locator(".cal-day.selected")).to_have_attribute("data-ymd", "2024-03-20")
    expect(toggle).to_have_attribute("aria-expanded", "true")

    # Um dia do mês vizinho leva o calendário para o mês dele, ainda aberto.
    cal.locator('.cal-day.out[data-ymd="2024-04-02"]').click()
    expect(field).to_have_value("02/04/2024")
    expect(cal.locator(".cal-title")).to_contain_text("abril")

    panel_page.locator("#filter-q").click()
    expect(cal).to_be_hidden()


def test_calendar_closes_when_leaving_incidents(panel_page: Page, panel_url: str) -> None:
    panel_page.goto(f"{panel_url}/ui")
    expect(panel_page.locator("#home")).to_be_visible()
    cal = panel_page.locator("#cal-popover")

    def pick_a_day() -> None:
        panel_page.locator("#tab-incidents").click()
        panel_page.locator('[data-cal-for="filter-from"]').click()
        cal.locator(".cal-day:not(.out)").first.click()
        expect(cal).to_be_visible()

    pick_a_day()
    panel_page.go_back()
    expect(panel_page.locator("#home")).to_be_visible()
    expect(cal).to_be_hidden()

    # Pelo teclado não há clique fora para fechar.
    pick_a_day()
    panel_page.locator("#tab-home").press("Enter")
    expect(cal).to_be_hidden()


def test_mascot_does_not_cover_or_block_the_draft_link(
    panel_page: Page, panel_url: str, api_gate: _ApiGate
) -> None:
    """Robô na tela não cobre nem bloqueia o "abrir rascunho" do incidente (#61)."""
    detail = panel_page.request.get(f"{panel_url}/api/incidents/inc-fix-01").json()
    detail["pr_draft"] = "# Rascunho fictício\n\nCorreção validada na sandbox."
    api_gate.override_json("/api/incidents/inc-fix-01", detail)
    # Robô visível, mas parado no canto: a patrulha não pode movê-lo no meio do teste.
    panel_page.add_init_script("localStorage.setItem('repromend.bot', 'corner')")
    try:
        panel_page.goto(f"{panel_url}/ui#incidents/inc-fix-01")
        mascot = panel_page.locator("#mascot")
        expect(mascot).to_be_visible()
        draft = panel_page.locator("#detail summary", has_text="abrir rascunho")
        expect(draft).to_be_visible()

        # Rolando o detalhe até o fim, o rascunho termina acima da faixa do robô:
        # nada do fim da tela fica preso embaixo dele.
        panel_page.evaluate(
            "() => { const d = document.getElementById('detail'); d.scrollTop = d.scrollHeight; }"
        )
        draft_box = draft.bounding_box()
        mascot_box = mascot.bounding_box()
        assert draft_box is not None and mascot_box is not None
        assert draft_box["y"] + draft_box["height"] <= mascot_box["y"] + 1, (
            "abrir rascunho termina sob o robô mesmo com o detalhe rolado até o fim"
        )

        # Alinha o robô bem sobre o "abrir rascunho", como na patrulha.
        panel_page.evaluate(
            """() => {
              const box = document.getElementById('mascot');
              const summary = [...document.querySelectorAll('#detail summary')]
                .find((el) => el.textContent.includes('abrir rascunho'));
              const detailEl = document.getElementById('detail');
              const m = box.getBoundingClientRect();
              const s = summary.getBoundingClientRect();
              box.style.transitionDuration = '0s';
              box.style.transform =
                `translateX(${s.x + s.width / 2 - (m.x + m.width / 2)}px)`;
              detailEl.scrollTop += (s.y + s.height / 2) - (m.y + m.height / 2);
            }"""
        )
        draft_box = draft.bounding_box()
        mascot_box = mascot.bounding_box()
        assert draft_box is not None and mascot_box is not None
        overlaps = (
            draft_box["x"] < mascot_box["x"] + mascot_box["width"]
            and mascot_box["x"] < draft_box["x"] + draft_box["width"]
            and draft_box["y"] < mascot_box["y"] + mascot_box["height"]
            and mascot_box["y"] < draft_box["y"] + draft_box["height"]
        )
        assert overlaps, "o robô não ficou sobre o abrir rascunho; teste não prova nada"

        # Sobre o conteúdo ele fica opaco e na frente, mas o clique chega ao rascunho.
        opacity = panel_page.evaluate(
            "() => getComputedStyle(document.querySelector('#mascot svg')).opacity"
        )
        assert opacity == "1"
        x = mascot_box["x"] + mascot_box["width"] / 2
        y = draft_box["y"] + draft_box["height"] / 2
        on_top = "([x, y]) => !!document.elementFromPoint(x, y).closest('#mascot')"
        assert panel_page.evaluate(on_top, [x, y]), "o robô deveria estar na frente"
        panel_page.mouse.click(x, y)
        expect(panel_page.locator("#detail pre", has_text="Rascunho fictício")).to_be_visible()
        expect(panel_page.locator("#mascot-say")).to_be_hidden()
    finally:
        api_gate.clear_override()


def test_mascot_talks_and_lets_the_page_scroll_on_the_incident_screen(
    panel_page: Page, panel_url: str
) -> None:
    panel_page.add_init_script("localStorage.setItem('repromend.bot', 'corner')")
    panel_page.set_viewport_size({"width": 1280, "height": 500})
    panel_page.goto(f"{panel_url}/ui#incidents/inc-fix-01")
    expect(panel_page.locator("#detail summary").first).to_be_visible()
    bot = panel_page.locator("#mascot-bot")
    say = panel_page.locator("#mascot-say")

    bot.hover()
    panel_page.evaluate("() => { document.getElementById('detail').scrollTop = 0; }")
    panel_page.mouse.wheel(0, 200)
    panel_page.wait_for_function("() => document.getElementById('detail').scrollTop > 0")

    # No fim da página só há a faixa vazia embaixo dele: o clique é do robô.
    panel_page.evaluate(
        "() => { const d = document.getElementById('detail'); d.scrollTop = d.scrollHeight; }"
    )
    bot.click()
    expect(say).to_be_visible()
    say.click()
    expect(say).to_be_hidden()
    bot.press("Enter")
    expect(say).to_be_visible()


def test_token_usage_tile_and_warning(panel_page: Page, panel_url: str, api_gate: _ApiGate) -> None:
    status = panel_page.request.get(f"{panel_url}/api/status").json()
    status["token_usage"] = {
        "total_tokens": 900_000,
        "calls": 12,
        "budget": 1_000_000,
        "percent": 90,
        "level": "warn",
        "rate_limited_at": None,
    }
    api_gate.override_json("/api/status", status)
    try:
        panel_page.goto(f"{panel_url}/ui")
        expect(panel_page.locator("#status")).to_contain_text("Tokens no mês")
        expect(panel_page.locator("#status")).to_contain_text("900.000")
        expect(panel_page.locator("#token-warning")).to_contain_text("90% do limite mensal")
        expect(panel_page.locator("#token-warning")).to_contain_text("só um aviso")
        status["token_usage"] = {
            **status["token_usage"],
            "total_tokens": 1_200_000,
            "percent": 120,
            "level": "over",
            "blocking": True,
        }
        api_gate.override_json("/api/status", status)
        expect(panel_page.locator("#token-warning")).to_contain_text("não é mais chamado")
        status["token_usage"] = {**status["token_usage"], "percent": 10, "level": "ok"}
        api_gate.override_json("/api/status", status)
        expect(panel_page.locator("#token-warning")).to_be_hidden()
    finally:
        api_gate.clear_override()


def test_panel_switches_to_english_and_back(panel_page: Page, panel_url: str) -> None:
    panel_page.goto(f"{panel_url}/ui")
    expect(panel_page.locator("html")).to_have_attribute("lang", "pt-BR")
    expect(panel_page.locator("#view-title")).to_have_text("Início")
    expect(panel_page.get_by_role("radio", name="Português")).to_be_checked()

    panel_page.get_by_role("radio", name="English").click()
    expect(panel_page.locator("html")).to_have_attribute("lang", "en")
    expect(panel_page.locator("#view-title")).to_have_text("Home")
    expect(panel_page.locator("#dash")).to_contain_text("Fix rate")
    # Textos que chegam prontos do daemon também mudam.
    expect(panel_page.locator("#security")).to_contain_text("Sandbox network isolation")

    panel_page.locator("#tab-incidents").click()
    expect(panel_page.get_by_placeholder("Search error, file or agent…")).to_be_visible()
    panel_page.locator("#list .item").first.click()
    expect(panel_page.locator("#detail")).to_contain_text("Timeline")

    panel_page.locator("#tab-connections").click()
    expect(panel_page.locator("#conn-pane")).to_contain_text("API key")

    # A escolha vale depois de recarregar, na mesma tela.
    panel_page.reload()
    expect(panel_page.locator("#view-title")).to_have_text("Connections")
    panel_page.get_by_role("radio", name="Português").click()
    expect(panel_page.locator("#view-title")).to_have_text("Conexões")


def test_panel_follows_the_browser_language(browser: Browser, panel_url: str) -> None:
    for locale, title in (("en-US", "Home"), ("de-DE", "Home"), ("pt-PT", "Início")):
        context = browser.new_context(locale=locale)
        try:
            page = context.new_page()
            page.route(re.compile(r"^https?://(?!127\.0\.0\.1)"), lambda route: route.abort())
            page.goto(f"{panel_url}/ui")
            expect(page.locator("#view-title")).to_have_text(title)
        finally:
            context.close()


def test_daemon_texts_shown_on_the_panel_have_a_translation(
    panel_page: Page, panel_url: str
) -> None:
    """Rótulos das configurações e verificações de segurança vêm em português do daemon."""
    panel_page.goto(f"{panel_url}/ui")
    checks = panel_page.request.get(f"{panel_url}/api/security").json()["checks"]
    texts = [field.label for field in FIELDS]
    texts += [text for check in checks for text in (check["title"], check["detail"])]
    panel_page.get_by_role("radio", name="English").click()
    expect(panel_page.locator("html")).to_have_attribute("lang", "en")
    same = panel_page.evaluate("(texts) => texts.filter((x) => trDaemon(x) === x)", texts)
    assert same == []


def test_incoming_webhooks_screen_turns_on_and_tests(panel_page: Page, panel_url: str) -> None:
    """Gerar o segredo, salvar e testar: as entregas assinadas aparecem na tela."""
    panel_page.goto(f"{panel_url}/ui#connections/webhooks")
    pane = panel_page.locator("#conn-pane")
    expect(pane).to_contain_text(f"{panel_url}/webhooks/github")
    expect(pane).to_contain_text(f"{panel_url}/ingest/sentry")
    expect(pane).to_contain_text("Desligado: salve o segredo acima para ligar.")
    pane.get_by_role("button", name="Gerar segredo para o GitHub").click()
    secret = panel_page.locator("#f-github_webhook_secret").input_value()
    assert re.fullmatch(r"[0-9a-f]{64}", secret)
    pane.get_by_role("button", name="Testar").click()
    expect(pane.locator(".result")).to_contain_text("GitHub: HTTP 200")
    expect(pane.locator("#webhook-live")).to_contain_text("conexão confirmada")
    expect(panel_page.locator('[data-pill="webhooks"]')).to_have_text("GitHub")
    panel_page.reload()
    expect(pane).to_contain_text("conexão confirmada")
    assert secret not in panel_page.content()
    saved = {"github_webhook_secret": None}
    panel_page.request.put(
        f"{panel_url}/api/settings", data=saved, headers={"X-ReproMend-Panel": "1"}
    )


def test_computer_screen_shows_notifications_and_autostart(
    panel_page: Page, panel_url: str
) -> None:
    panel_page.goto(f"{panel_url}/ui#connections/computer")
    pane = panel_page.locator("#conn-pane")
    expect(pane).to_contain_text("-m repromend autostart enable")
    expect(pane).to_contain_text("Avisar neste computador")
    pane.get_by_role("button", name="Mostrar aviso de teste").click()
    expect(pane.locator(".result")).to_contain_text("Notificação de teste:")


def test_export_filtered_incidents_as_csv(panel_page: Page, panel_url: str) -> None:
    """Exportar CSV baixa a lista filtrada com data, status, agente, arquivo e tipo."""
    import csv
    import io

    panel_page.goto(f"{panel_url}/ui#incidents")
    expect(panel_page.locator("#list .item")).to_have_count(14)
    panel_page.locator("#filter-q").fill("TimeoutError")
    expect(panel_page.locator("#list .item")).to_have_count(1)

    with panel_page.expect_download() as caught:
        panel_page.locator("#filter-export").click()
    download = caught.value
    assert download.suggested_filename == "repromend-incidents.csv"
    path = download.path()
    assert path is not None
    rows = list(csv.reader(io.StringIO(Path(path).read_text(encoding="utf-8-sig"))))

    assert rows[0] == ["date", "status", "agent", "file", "exception_type"]
    assert len(rows) == 2
    datetime.fromisoformat(rows[1][0])
    assert rows[1][1:] == [
        "externo",
        "pedidos-guardian",
        "app/modules/pedidos/gateway.py",
        "TimeoutError",
    ]


def test_export_csv_neutralises_formula_cells(panel_page: Page, panel_url: str) -> None:
    """Células que começam com =, +, - ou @ recebem apóstrofo para não virarem fórmula."""
    import csv
    import io

    now_iso = datetime.now(UTC).isoformat()
    base = {
        "timestamp": now_iso,
        "exception_message": "formula",
        "culprit_function": "run",
        "status": "fixed",
        "last_step": "pr",
        "updated_at": now_iso,
    }
    incidents = [
        {
            **base,
            "event_id": "inc-csv-01",
            "exception_type": "=1+1",
            "culprit_file": "@app/evil.py",
            "agent": "+agent",
        },
        {
            **base,
            "event_id": "inc-csv-02",
            "exception_type": "-2",
            "culprit_file": "-app/other.py",
            "agent": "@agent",
        },
    ]
    panel_page.route(
        re.compile(r"/api/incidents\?.*$"),
        lambda route: route.fulfill(json={"incidents": incidents}),
    )
    panel_page.goto(f"{panel_url}/ui#incidents")
    expect(panel_page.locator("#list .item")).to_have_count(2)

    with panel_page.expect_download() as caught:
        panel_page.locator("#filter-export").click()
    path = caught.value.path()
    assert path is not None
    rows = list(csv.reader(io.StringIO(Path(path).read_text(encoding="utf-8-sig"))))[1:]
    assert sorted(tuple(row[2:]) for row in rows) == sorted(
        [
            ("'+agent", "'@app/evil.py", "'=1+1"),
            ("'@agent", "'-app/other.py", "'-2"),
        ]
    )


def test_export_csv_includes_all_filtered_incidents(panel_page: Page, panel_url: str) -> None:
    """Exportar CSV carrega todas as páginas do filtro, não só as que já estão na tela."""
    import csv
    import io
    from urllib.parse import parse_qs, urlparse

    now_iso = datetime.now(UTC).isoformat()
    base = {
        "timestamp": now_iso,
        "exception_message": "formula",
        "culprit_function": "run",
        "culprit_file": "app/modules/pedidos/gateway.py",
        "agent": "pedidos-guardian",
        "status": "fixed",
        "last_step": "pr",
        "updated_at": now_iso,
    }
    incidents = [
        {
            **base,
            "event_id": f"inc-many-{index:03d}",
            "exception_type": f"erro {index} não reproduziu",
        }
        for index in range(260)
    ]

    def route_incidents(route: Route) -> None:
        query = parse_qs(urlparse(route.request.url).query)
        limit = int(query.get("limit", ["50"])[0])
        offset = int(query.get("offset", ["0"])[0])
        route.fulfill(json={"incidents": incidents[offset : offset + limit]})

    panel_page.route(re.compile(r"/api/incidents\?.*$"), route_incidents)
    panel_page.goto(f"{panel_url}/ui#incidents")
    expect(panel_page.locator("#list .item")).to_have_count(200)

    with panel_page.expect_download() as caught:
        panel_page.locator("#filter-export").click()
    path = caught.value.path()
    assert path is not None
    rows = list(csv.reader(io.StringIO(Path(path).read_text(encoding="utf-8-sig"))))
    assert len(rows) == 261
    assert {row[4] for row in rows[1:]} == {f"erro {index} não reproduziu" for index in range(260)}


def test_sentry_delivery_opens_its_incident(panel_page: Page, panel_url: str) -> None:
    api.webhook_log.record("sentry", "error", "incident", "KeyError", event_id="inc-fail-02")
    api.webhook_log.record("github", "pull_request", "interrupted", "PR #1")
    panel_page.goto(f"{panel_url}/ui#connections/webhooks")
    live = panel_page.locator("#webhook-live")
    expect(live).to_contain_text("interrompido")
    expect(live).to_contain_text("reenvie a entrega em Recent Deliveries")
    live.get_by_role("link", name="Abrir incidente").click()
    expect(panel_page).to_have_url(re.compile(r"#incidents/inc-fail-02$"))


def test_export_csv_shows_a_message_when_it_fails(panel_page: Page, panel_url: str) -> None:
    panel_page.goto(f"{panel_url}/ui#incidents")
    expect(panel_page.locator("#list .item")).to_have_count(14)
    panel_page.route(
        re.compile(r"/api/incidents\?.*offset="),
        lambda route: route.fulfill(status=500, json={"detail": "falha fictícia"}),
    )
    button = panel_page.locator("#filter-export")
    button.click()
    expect(panel_page.get_by_text("Não foi possível exportar: falha fictícia")).to_be_visible()
    expect(button).to_be_enabled()
