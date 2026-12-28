# Changelog

All notable changes to **ReproMend** are documented in this file.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and Semantic Versioning.

## [Unreleased]

## [0.3.2] — Pre-release

### Changed
- `agent-scope.yaml` with an unknown key is now rejected instead of silently ignored. Run `repromend validate-config` after updating.
- The `repromend init` templates use project-neutral names (`app-sandbox:test`, `app_test`).
- Ruff is pinned in the `dev` extra, so CI and local checks format the code the same way.

### Added
- `repromend incidents` lists local incidents without the daemon (`--status`, `--limit`).
- `repromend validate-config --json`, `repromend --version` and `repromend init --template minimal` (for projects without a database).
- `repromend serve --repo`, which remembers the last application served.
- The daemon and the panel warn about events outside every agent's `owner_paths`; the warning survives a restart and can be cleared.
- `CONTRIBUTING.md` in English, with the Portuguese version kept.
- Monthly token usage on the panel and in `GET /api/status` (`token_usage`), with warnings for an optional `REPROMEND_MONTHLY_TOKEN_BUDGET` (80% and 100%) and for provider rate limits. Advisory by default.
- Optional `REPROMEND_TOKEN_BUDGET_BLOCK=true` stops calling the model once the monthly token budget is reached.
- Expanded secret & session hardening: URI credential stripping for PostgreSQL/Redis/AMQP/MongoDB, regex redaction & scanning for API keys/tokens/JWTs/PEM keys, expanded sensitive session headers (`X-Supabase-Key`, `X-Custom-JWT`, `X-Refresh`, `X-CSRF`), global secret scrubbing across healing/PR/CLI error paths, guardrail & PR secret blocking, per-request CSP script nonces (removing `'unsafe-inline'` from `script-src`), Windows NTFS ACL restriction on `settings.json`, and **Bloquear sessão** button in `/ui`.
- Marker legend panels (`? Marcadores`) and hover tooltips across **Atividade ao vivo**, **Ciclo / Linha do Tempo**, **Calendário**, and **Verificações de segurança** explaining every status dot, pulsing beacon, arrow, and time delta.
- Read-only Scope & Triage Simulator (`daemon/simulator.py`, `POST /api/simulate`, and Home simulator tool) to test routing, AST context, external triage, and traversal blocking with 0 LLM tokens.
- Proactive PR Audit Inspector (`EventStore.proactive_report_detail()`, `GET /api/proactive/{report_id}`, and expandable findings/test/evidence viewer in `/ui`).
- Directed cycle pipeline with animated directional arrows (`Recebido -> Contexto -> RED -> GREEN -> PR`), live status/stall strip, and connected vertical timeline with step deltas and `AGORA` / `PARADO AQUI` live beacons.
- Live Flow Monitor inside **Atividade ao vivo** backed by `active_incidents` in `GET /api/status`, showing active/paused cycles and overall live health with 1-click navigation.
- Live security posture checks (`daemon/security_checks.py`, `GET /api/security`, and **Verificações de segurança** card on `/ui`) auditing auth, sandbox network isolation, `auto_merge`, scope boundaries, state protection, HMAC webhooks, and alert PII masking.
- Defense-in-depth HTTP security headers middleware (`Content-Security-Policy`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`), `Origin` / `Sec-Fetch-Site` anti-CSRF verification on panel actions, and memory note control-char stripping + cap.
- Robot-triggered radial theme transition animation (hop + glowing visor + pixel sparks + expanding light/dark wave) when switching Light/Dark modes in `/ui`.
- Custom Kintsugi Lab date picker popover replacing native browser `<input type="date">` popups, with incident-day dots and range highlight.
- Interactive Manual Mode response submission directly from the Web Panel (`POST /api/incidents/{event_id}/manual-response` + 1-click "Copiar prompt completo" and JSON editor).
- Downloadable `git apply`-ready unified patch export (`unified_patch()`, `GET /api/incidents/{event_id}/patch`, and "Baixar .patch" button in `/ui`).
- Interactive module memory curation (`POST/DELETE /api/agents/{agent_name}/memory` + inline add/remove invariant controls on the Guardians card).
- Cooldown inspection and reset (`CooldownStore.list_entries()` / `clear()`, `GET/DELETE /api/cooldowns`, and panel reset controls).
- Date-range (`since` / `until`) and full-text (`q`, `agent`, `status`) filtering on `GET /api/incidents` and `EventStore.list_incidents()` (filtering applied before `limit`).
- Instant search bar and date-range inputs (`De` / `Até`) in the Web Panel Incidents list.
- `GET /api/agents` and `GET /api/proactive` protected endpoints exposing configured module guardians, learned invariants (`.repromend/memory/*.md`), and saved proactive PR audit reports.
- **Guardiões & Memória de Módulo** live overview card on the Web Panel home screen.
- One-click **Copiar resumo** (Markdown incident summary export) on incident details.
- GitHub Issue Forms (`.github/ISSUE_TEMPLATE/`), PR template, and redesigned Kintsugi Lab README visuals.

### Fixed
- The panel's date picker no longer closes when you click a day; Escape, a click outside or its button close it, and it works with the keyboard.
- The SDK accepts a daemon address without `/events`.
- The model receives the code of the commit where the incident happened.
- The daemon log no longer repeats the incident ID taken from the diff request URL.
- A configuration file that is not UTF-8, and an `init` output that cannot be written or is a folder, report a clear error instead of a traceback.
- Removing a module invariant asks for confirmation and keeps the keyboard focus.
- The panel lists every cooldown it counts, no longer shows a normal model wait as stopped, is keyboard accessible in the incident list and uses system fonts, so it works offline.
- The robot stays in front of the incidents page, and clicks pass through it.
- Fixed Web Panel scroll resetting every 2 seconds by skipping unchanged poll DOM rebuilds and preserving `#detail`, `#list`, and `<pre>` scroll positions.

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
