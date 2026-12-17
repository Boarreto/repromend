# Changelog

All notable changes to **ReproMend** are documented in this file.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and Semantic Versioning.

## [Unreleased]

### Added
- Date-range (`since` / `until`) and full-text (`q`, `agent`, `status`) filtering on `GET /api/incidents` and `EventStore.list_incidents()` (filtering applied before `limit`).
- Instant search bar and date-range inputs (`De` / `Até`) in the Web Panel Incidents list.
- `GET /api/agents` and `GET /api/proactive` protected endpoints exposing configured module guardians, learned invariants (`.repromend/memory/*.md`), and saved proactive PR audit reports.
- **Guardiões & Memória de Módulo** live overview card on the Web Panel home screen.
- One-click **Copiar resumo** (Markdown incident summary export) on incident details.
- GitHub Issue Forms (`.github/ISSUE_TEMPLATE/`), PR template, and redesigned Kintsugi Lab README visuals.

## [0.3.1] — Pre-release

### Added
- Multi-model management in `/ui` (`POST /api/models/*`) with per-model keys and quick switcher.
- Sentry webhook ingestion (`POST /ingest/sentry`) with HMAC-SHA256 verification and defensive server-side redaction.
- Proactive PR Mode (`repromend audit-pr`, `POST /webhooks/github`, reusable GitHub Action, sandbox-proven edge-case probing, and in-place PR comment updates).
- Line-by-line patch diff endpoint (`GET /api/incidents/{event_id}/diff`) and panel diff viewer.
- Commit-pinned scope context reading (`git show` / `git ls-tree`) and automatic `.gitignore` protection for `.repromend/`.
- Playwright browser test suite (`tests/panel/`).

## [0.2.0] — Initial MVP

### Added
- Scoped ASGI middleware (`repromend.sdk`), PII sanitization, and deterministic fingerprinting.
- FastAPI daemon, SQLite cooldown deduplication, `EventStore`, and external outage triage (`daemon/triage.py`).
- Isolated Docker sandbox (`internal=True`, `cap_drop=ALL`, optional `tmpfs` PostgreSQL) with RED-before-GREEN healing loop via LiteLLM or Manual Mode.
- Auditable GitHub PR creation (`PyGithub`) with dry-run local drafts and webhook alerts.
