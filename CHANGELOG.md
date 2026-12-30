# Changelog

All notable changes to **ReproMend** are documented in this file.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and Semantic Versioning.

## [Unreleased]

### Added
- The incident list can be exported to a CSV file, with all the incidents that match the current filter.

### Changed
- The CLI and the daemon start much faster, because LiteLLM is loaded only when the model is called. `repromend --version` went from about 20 seconds to 2 on a Windows laptop. The first model call after a start takes that time instead.
- **Clear all**, in the cooldown box, asks for confirmation.

### Fixed
- Webhook deliveries no longer stay "in progress" forever. A Sentry delivery that starts a cycle links to its incident, and a GitHub audit cut short by a daemon stop is shown as interrupted.
- The cooldown box shows only the errors that would still be skipped, and no longer lists expired cooldowns.

## [1.1.0]

### Security
- The sandbox clone no longer shares Git object files with your repository. When both were on the same disk, code running in the sandbox could overwrite them and corrupt the history of the original repository.
- Every request body is limited to 1 MB before the token is checked. A client without the token could make the daemon read a body of any size into memory. The webhooks keep their own 5 MB limit.
- The daemon keeps only the last 1 MB of stdout and of stderr from each sandbox command. A test that never stopped printing could exhaust its memory.
- `/docs`, `/redoc` and `/openapi.json` are gone: they answered without the token.
- API keys and JWTs in the request path are redacted by the SDK and by the daemon, as they already were in the query, headers and body.
- Errors while reading `agent-scope.yaml` or a saved event are cleaned of credentials before they reach the timeline, and `GET /incidents` returns at most 200 incidents.

### Added
- The web panel is available in English and Portuguese. It follows the browser language, and a switch next to the theme selector changes it. Diagnoses and error messages written by the daemon are still in Portuguese.
- Desktop notifications on Windows, macOS and Linux when an incident ends, with no webhook and no change to your project. Choose when they appear in **Connections, This computer**, or with `REPROMEND_DESKTOP_NOTIFICATIONS` (`results`, `all` or `off`).
- `repromend autostart enable`, `disable` and `status`: the daemon starts without a window when you sign in, and is reopened if it crashes.
- **Connections, Incoming webhooks**: save the GitHub and Sentry secrets on the panel, see the latest deliveries and how each one ended, and send a signed test delivery. The environment variables still work.
- `python -m repromend` runs the same command line as `repromend`.

### Changed
- Alerts are sent again, up to twice, when the receiver is unreachable or answers 429 or 5xx. Slack and Discord webhook URLs now receive the format each one expects.
- `repromend alert-test` also uses the webhook saved on the panel.
- The panel shows the full version number.
- Desktop notifications are on by default. Set `REPROMEND_DESKTOP_NOTIFICATIONS=off` to turn them off.

### Fixed
- A pull request audit started by a webhook no longer fails when its commits are already in the local repository and the remote cannot be reached.
- The mascot can be clicked on the incident screen again, without covering the links under it.

## [1.0.0]

First stable release, for Python ASGI applications tested with `pytest`. From here on, `agent-scope.yaml`, the CLI, the environment variables and the SDK follow Semantic Versioning: a breaking change needs a new major version.

### Added
- `repromend doctor` checks Docker, the repository, `agent-scope.yaml`, each agent's files, the sandbox image and the model, and says how to fix what is missing. It never calls the model or shows a key.
- `repromend prune --older-than 90d` (with `--dry-run`) deletes old incidents and PR audits. `REPROMEND_RETENTION_DAYS` does it at daemon startup and once a day; off by default. Unfinished incidents, agent memories and settings are kept.
- Generated patches and tests that add command execution, skipped tests, silenced checks or swallowed exceptions, or that remove a decorator or a `Depends`/`Security` dependency, are refused before they run. Turn it off per agent with `guardrails.block_unsafe_changes: false`.

### Changed
- When the generated test does not reproduce the bug, the agent shows the sandbox output to the model and tries again, up to three tests per incident. It used to give up on the first one. Manual mode still stops at the first.
- `repromend replay` and `repromend audit-pr` use the model, server and key saved in the panel, like the daemon. A model saved in the panel now takes precedence over `LLM_MODEL` in these commands; `--model` still wins.

### Fixed
- Proactive mode reports a bug proven in a function, parameter or attribute that the PR adds to an existing file. It used to discard the test because it could not run on the base version.
- A generated regression test that is not valid Python is requested again instead of ending the cycle.
- `replay` and `audit-pr` mask the secrets saved in the panel in everything they record.

## [0.3.3] — Pre-release

### Added
- `capture_exception` in `repromend.sdk` reports errors from scripts, queue consumers and scheduled jobs, outside HTTP requests.
- **Carregar mais** on the panel reaches incidents beyond the newest 200; `GET /api/incidents` accepts `offset`.
- The proactive mode example is documented in English, with the Portuguese version kept.

### Changed
- `repromend incidents --status` now rejects an unknown or empty value with exit code 2 and lists the valid ones, instead of printing an empty list.
- The panel's search, agent and date filters are applied by the daemon, so they also find older incidents.
- The pre-commit Ruff hooks use the same version as CI and also format the code.

### Fixed
- `repromend incidents` no longer crashes when redirected output cannot represent a character in a file name.
- An event outside every agent's `owner_paths` is answered normally when its counter cannot be saved, instead of returning 500.
- A long sandbox command wraps in the incident detail instead of causing horizontal scroll.
- SDK warnings no longer show credentials or query parameters from the daemon address.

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
