# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Testes de prevenção de vazamento de chaves de API, cookies/sessão e guarda de segredos."""

import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from repromend.daemon import alerts, api
from repromend.daemon.orchestrator.loop import HealingOrchestrator, HealingOutcome
from repromend.daemon.settings import SettingsStore
from repromend.daemon.storage import EventStore
from repromend.daemon.vcs.github_pr import GitHubPRCreator
from repromend.schemas.config import AgentScopeConfig, TestCommandsConfig
from repromend.schemas.events import ErrorEvent, StackFrame
from repromend.sdk.sanitizer import (
    find_secret_patterns,
    redact_body,
    redact_secret_patterns,
    redact_value,
    scrub_secrets,
    strip_url_secrets,
)

FAKE_ANTHROPIC = "sk-ant-api03-1234567890abcdef1234567890"
FAKE_OPENAI = "sk-proj-1234567890abcdef1234567890"
FAKE_GEMINI = "AIzaSyD1234567890abcdef1234567890abcd"
FAKE_GH = "ghp_1234567890abcdef1234567890abcdef1234"
FAKE_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)


def test_strip_url_secrets_covers_database_and_cache_uris() -> None:
    pg = "erro em postgresql://postgres:SenhaDoBanco123@db.abc.supabase.co:5432/postgres?ssl=1"
    pg_driver = "postgresql+psycopg://app:S3nha!@localhost:5432/erp"
    redis = "redis://:RedisPass999@10.0.0.5:6379/0"
    amqp = "amqp://guest:FilaSecreta@rabbitmq:5672/vhost"

    assert strip_url_secrets(pg) == "erro em postgresql://db.abc.supabase.co:5432/postgres"
    assert strip_url_secrets(pg_driver) == "postgresql+psycopg://localhost:5432/erp"
    assert strip_url_secrets(redis) == "redis://10.0.0.5:6379/0"
    assert strip_url_secrets(amqp) == "amqp://rabbitmq:5672/vhost"


@pytest.mark.parametrize(
    "sample",
    [
        f"Invalid API key: {FAKE_ANTHROPIC}",
        f"OpenAI rejected {FAKE_OPENAI}",
        f"Google error {FAKE_GEMINI}",
        f"GitHub auth {FAKE_GH}",
        f"Authorization: Bearer {FAKE_JWT}",
        (
            "-----BEGIN PRIVATE KEY-----\n"
            "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw\n"
            "-----END PRIVATE KEY-----"
        ),
    ],
)
def test_redact_and_find_secret_patterns(sample: str) -> None:
    cleaned = redact_secret_patterns(sample)
    assert "[REDACTED]" in cleaned
    for token in (FAKE_ANTHROPIC, FAKE_OPENAI, FAKE_GEMINI, FAKE_GH, FAKE_JWT, "MIIEvQIBADAN"):
        assert token not in cleaned
    assert find_secret_patterns(sample)


def test_sensitive_session_and_auth_headers_are_redacted() -> None:
    cleaned = redact_value(
        {
            "Cookie": "sid=segredo",
            "Set-Cookie": "sid=segredo; HttpOnly",
            "X-Supabase-Key": "chave-supabase",
            "X-Custom-JWT": "valor-jwt",
            "X-Refresh": "refresh-123",
            "X-CSRF": "csrf-123",
            "X-Normal": f"Bearer {FAKE_JWT}",
        }
    )
    for header in (
        "Cookie", "Set-Cookie", "X-Supabase-Key", "X-Custom-JWT", "X-Refresh", "X-CSRF"
    ):
        assert cleaned[header] == "[REDACTED]"
    assert FAKE_JWT not in cleaned["X-Normal"]
    assert FAKE_ANTHROPIC not in str(redact_body({"msg": f"erro {FAKE_ANTHROPIC}"}))


def test_settings_rejects_credentials_in_non_secret_urls_and_collects_env_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SettingsStore(tmp_path / "settings.json")
    with pytest.raises(ValueError, match="usuário ou senha"):
        store.update({"llm_api_base": "http://user:pass@ollama.local:11434"})
    with pytest.raises(ValueError, match="usuário ou senha"):
        store.update({"public_url": "https://admin:segredo@painel.example"})

    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI)
    monkeypatch.setenv("REPROMEND_SENTRY_WEBHOOK_SECRET", "segredo-sentry-webhook-123")
    secrets = store.secret_values()
    assert FAKE_GEMINI in secrets
    assert "segredo-sentry-webhook-123" in secrets
    assert FAKE_GEMINI not in scrub_secrets(f"falha com {FAKE_GEMINI}", secrets)


def test_healing_job_failure_scrubs_api_keys_from_progress_and_alerts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = EventStore(tmp_path / "state")
    settings = SettingsStore(tmp_path / "state" / "settings.json")
    settings.update({"llm_model": "gemini/gemini-3.5-flash", "llm_api_key": FAKE_GEMINI})
    monkeypatch.setattr(api, "event_store", store)
    monkeypatch.setattr(api, "settings", settings)

    def boom(event: ErrorEvent, progress: Any) -> None:
        raise RuntimeError(
            f"Provider rejected key {FAKE_GEMINI} and {FAKE_ANTHROPIC} on "
            "postgresql://postgres:DbSecret@db.local:5432/app"
        )

    sent_alerts: list[dict[str, Any]] = []
    monkeypatch.setattr(api, "_heal", boom)
    monkeypatch.setattr(api, "notify", lambda payload, progress: sent_alerts.append(payload))

    event = ErrorEvent(
        event_id="evt-scrub-1",
        fingerprint="fp-scrub",
        exception_type="ValueError",
        exception_message="erro",
        culprit_file="app/estoque/service.py",
        culprit_function="fn",
        frames=[],
    )
    store.save_event(event)
    api._run_healing_job(event)

    progress_raw = (store.progress_dir / "evt-scrub-1.jsonl").read_text(encoding="utf-8")
    alert_raw = str(sent_alerts[0])
    for secret in (FAKE_GEMINI, FAKE_ANTHROPIC, "DbSecret"):
        assert secret not in progress_raw
        assert secret not in alert_raw


def test_guardrails_and_pr_creator_block_hardcoded_secrets(tmp_path: Path) -> None:
    agent = AgentScopeConfig(
        name="estoque",
        owner_paths=["app/estoque/**"],
        test_commands=TestCommandsConfig(unit="pytest"),
    )
    orch = HealingOrchestrator(
        model="mock",
        runner=None,  # type: ignore[arg-type]
        state_dir=tmp_path,
        known_secrets=("minha-chave-interna-123456",),
    )

    err_pattern = orch._validate_guardrails(
        {"app/estoque/service.py": f'API_KEY = "{FAKE_ANTHROPIC}"\n'}, agent
    )
    assert err_pattern is not None and "segredo" in err_pattern

    err_known = orch._validate_guardrails(
        {"app/estoque/service.py": 'TOKEN = "minha-chave-interna-123456"\n'}, agent
    )
    assert err_known is not None and "segredo" in err_known

    event = ErrorEvent(
        event_id="evt-pr-sec",
        fingerprint="fp-pr-sec",
        exception_type="ValueError",
        exception_message="erro",
        culprit_file="app/estoque/service.py",
        culprit_function="fn",
        frames=[],
    )
    outcome = HealingOutcome(
        status="fixed",
        iterations_used=1,
        patches={"app/estoque/service.py": f'KEY = "{FAKE_GH}"\n'},
    )
    creator = GitHubPRCreator(token="ghp_token", repo_full_name="a/b", dry_run=False)
    pr_res = creator.create_fix_pr("estoque", event, outcome)
    assert pr_res.created is False
    assert "bloqueado por segurança" in pr_res.message


def test_ui_emits_unique_csp_nonce_per_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("REPROMEND_TOKEN", raising=False)
    client = TestClient(api.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 50000))

    r1 = client.get("/ui")
    r2 = client.get("/ui")
    m1 = re.search(r"'nonce-([^']+)'", r1.headers["content-security-policy"])
    m2 = re.search(r"'nonce-([^']+)'", r2.headers["content-security-policy"])
    assert m1 and m2 and m1.group(1) != m2.group(1)
    assert f'<script nonce="{m1.group(1)}">' in r1.text
    assert f'<script nonce="{m2.group(1)}">' in r2.text


def test_alert_full_mode_still_redacts_api_keys_and_db_passwords() -> None:
    event = ErrorEvent(
        event_id="evt-alert-sec",
        fingerprint="fp-a",
        exception_type="RuntimeError",
        exception_message=f"Falha {FAKE_OPENAI} em postgresql://u:DbPass@db:5432/x",
        culprit_file="app/a.py",
        culprit_function="f",
        frames=[StackFrame(filename="app/a.py", lineno=1, function="f", code_line=FAKE_GEMINI)],
    )
    payload = alerts.build_alert(event, "error", detail="full")
    assert FAKE_OPENAI not in payload["text"]
    assert "DbPass" not in payload["text"]
