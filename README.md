# ReproMend

<p align="center"><a href="README.md"><strong>English</strong></a> · <a href="README.pt-BR.md">Português (Brasil)</a></p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB.svg?logo=python&logoColor=white" alt="Python 3.11 or newer">
  <img src="https://img.shields.io/badge/status-pre--release-orange.svg" alt="Pre-release">
  <a href="https://github.com/Boarreto/repromend/issues"><img src="https://img.shields.io/github/issues/Boarreto/repromend" alt="GitHub issues"></a>
</p>

<p align="center"><img src="docs/assets/repromend-banner.svg" width="100%" alt="ReproMend: debug incidents, prove fixes, ship with confidence." /></p>

> **Turn application errors into tested, reviewable pull requests.**

ReproMend is a self-hosted debugging agent for Python ASGI applications. It captures unhandled exceptions, assigns each incident to an agent scoped to the affected module, reproduces the failure in an isolated Docker sandbox, and proposes a fix only after the regression test and project checks pass.

You choose the model provider and define what each agent can read or change in `agent-scope.yaml`. Every fix is delivered as a GitHub pull request or a local draft for human review; ReproMend never merges changes automatically.

**At a glance:** Python 3.11+ · FastAPI/Starlette · Docker · pytest · LiteLLM-supported models or manual mode

### How it works

<p align="center"><img src="docs/assets/incident-workflow.svg" width="100%" alt="Four steps: capture an exception, reproduce it with a failing test, validate the fix in Docker, and deliver a pull request draft for review." /></p>

[Try the demo](examples/demo/README.md) · [Read the architecture](docs/ARCHITECTURE.md) · [Contribute](CONTRIBUTING.md) · [Report an issue](https://github.com/Boarreto/repromend/issues)

---

## Status — v0.3.1, pre-release

The healing cycle has been exercised on a pilot ERP incident and in the included demo. In the demo, ReproMend captured the exception, generated a regression test, validated the proposed fix in the sandbox, and produced a local pull request draft. API-backed model runs have also completed on a three-module test project.

The project is still evolving. End-to-end validation with a local model and the proactive PR workflow against a live GitHub pull request are not yet complete. See the [roadmap](docs/ROADMAP.md) for planned work.

## Why ReproMend

- **Scoped by design:** assign agents to specific modules with `owner_paths`; provide dependencies as read-only context.
- **Prove before proposing:** a fix must pass the regression test, lint, and configured unit and contract tests in a clean sandbox.
- **Run on your infrastructure:** self-host the daemon and choose your LLM provider, or use manual mode without an API key.
- **Review every change:** receive a GitHub pull request or local draft; ReproMend does not auto-merge.
- **Triage external failures:** identify common upstream outages and send actionable webhook alerts without invoking the LLM.

<p align="center"><img src="docs/assets/module-scope.svg" width="100%" alt="A module agent can change its owned files and receives read-only context from neighboring modules." /></p>

## Capabilities

- **SDK (`repromend.sdk`):** ASGI middleware captures unhandled exceptions, redacts sensitive fields, and reports incidents without delaying the application response.
- **Daemon (`repromend.daemon`):** authenticated event intake, fingerprint-based deduplication, incident history, GitHub PR webhooks, and Sentry ingestion.
- **Module-scoped context:** each agent declares `owner_paths` and `read_only_context` in `agent-scope.yaml`; dependency context is limited to public AST signatures.
- **Isolated validation:** clone at the incident commit, internal Docker network, dropped capabilities, command timeouts, and optional ephemeral PostgreSQL.

<p align="center"><img src="docs/assets/docker-sandbox.svg" width="100%" alt="A clean repository clone is validated in an isolated Docker sandbox with optional temporary PostgreSQL and no internet access by default." /></p>
- **RED/GREEN workflow:** structured model responses, required regression reproduction, scope guardrails, and learned module invariants.
- **Proactive PR review:** `repromend audit-pr` and GitHub integration audit changes against module invariants before merge.
- **Incident triage and alerts:** classify common third-party failures and send outcome notifications through a configurable webhook.
- **Web panel (`/ui`):** follow incident progress, sandbox output, model exchanges, connections, and PR drafts.

## Contents

- [Try it in 5 minutes](#try-it-in-5-minutes)
- [Getting started](#getting-started-powershell)
- [Security](#security)
- [Known limitations](#known-limitations)
- [Documentation and roadmap](#documentation--roadmaps-portuguese)

---
## Repository structure

```text
repromend/
├── LICENSE / CONTRIBUTING.md / SECURITY.md
├── README.md / README.pt-BR.md
├── docs/
│   ├── VISION_AND_MARKET.md               # Product vision and market comparison
│   ├── ARCHITECTURE.md                    # Technical architecture and end-to-end flow
│   ├── ERP_BENCHMARK_CASES.md             # Benchmark strategy and 5 pilot ERP cases
│   ├── LICOES.md                          # Bug patterns checked by every agent
│   ├── panel.md                           # Starting the daemon and using the web panel
│   ├── ROADMAP.md                         # Master Roadmap
│   └── roadmaps/
│       ├── 01_PROACTIVE_PR_MODE.md        # Stage 1 (v0.3): Proactive PR Mode & Mutation Testing
│       ├── 02_MULTILANG_TREESITTER.md     # Stage 2 (v0.4): Multi-language via Tree-sitter
│       ├── 03_OBSERVABILITY_ADAPTERS.md   # Stage 3 (v0.5): OTel, Sentry, Loki & JSON Logs
│       ├── 04_SANDBOX_AND_QUEUE_SCALE.md  # Stage 4 (v0.6): Redis/ARQ, Postgres TEMPLATE & Firecracker/E2B
│       ├── 05_SEMANTIC_MEMORY_MULTIAGENT.md # Stage 5 (v0.7): Vector Memory & Multi-Agent Coordination
│       └── 06_GOVERNANCE_SECURITY_METRICS.md # Stage 6 (v1.0): Budgets, Dashboard & Enterprise Hardening
├── examples/demo/                         # Demo: inventory API with an intentional bug
├── examples/erp/                          # Sample agent-scope.yaml, Dockerfile, and Compose for an ERP
├── examples/proactive/                    # Reusable GitHub Action usage example for Proactive PR Mode
├── scripts/check_panel.mjs                # Validates inline JavaScript syntax in the web panel
├── scripts/smoke_test_runner.py           # Direct smoke test for Docker SandboxRunner
├── scripts/pixel_repromend.py             # Generates the pixel-art animation at the top
├── src/repromend/                         # Source code (schemas, sdk, and daemon)
└── tests/                                 # Unit test suite
```

---

## Try it in 5 minutes

The [`examples/demo`](examples/demo) directory ships an inventory API with an intentional bug (division by zero when querying stock coverage for a product with zero sales), an agent scoped to the inventory module, and contract tests with a neighboring module. The [walkthrough](examples/demo/README.md) starts the daemon and API, triggers the error, and shows the RED/GREEN healing loop in the panel all the way to the PR draft. No LLM key is required: in manual mode, the demo includes pre-built answers.

<p align="center"><img src="docs/assets/repromend.gif" width="640" alt="The demo animation shows a bug reproduced, fixed, tested, and prepared for review." /></p>

## Getting started (PowerShell)

The steps below take you from cloning to your first healed incident. Commands use PowerShell on Windows; on Linux and macOS, replace `.\.venv\Scripts\Activate.ps1` with `source .venv/bin/activate` and `$env:NAME = "value"` with `export NAME="value"`.

### 0. Prerequisites

- Python 3.11 or newer, and Git.
- Running Docker daemon (Docker Desktop open on Windows/macOS): every fix is validated inside a container.
- A Python ASGI application (FastAPI or Starlette) tested with `pytest`, inside a Git repository with at least one commit.
- An LLM: an API key (Gemini, Anthropic, OpenAI, etc.), an Ollama server on your network, or none at all in manual mode.

### 1. Install

```powershell
git clone https://github.com/Boarreto/repromend.git
cd repromend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[sdk,daemon,dev]"
repromend --help     # init, validate-config, serve, smoke, replay, audit-pr, and alert-test
repromend --version  # installed version, the same one GET /health reports
pytest -q            # optional: the test suite requires neither Docker nor an LLM
```

The package is not published on PyPI yet: the `repromend` command is available in the virtual environment where you installed it. Activate `.venv` in each new terminal.

ReproMend reads configuration from environment variables in the terminal where it runs. It does **not** load `.env` files automatically: [`.env.example`](.env.example) documents all variables and default values. Model, API key, GitHub credentials, and alert webhooks can also be saved directly in the web panel (Step 5) so they persist across terminals.

### 2. Declare your agents

Place `agent-scope.yaml` at the root of your application repository. Each agent owns a module (`owner_paths`) and defines how to test it. Generate a starter file:

```powershell
cd C:\path\to\your-app
repromend init       # creates agent-scope.yaml in the current folder (never overwrites an existing file)
```

If your project has no database, run `repromend init --template minimal` instead.
It omits `sandbox.postgres` and `sandbox.setup_commands`. The default (`--template postgres`) includes Postgres and an Alembic migration.

Tailor the generated file to your project:

- `sandbox.base_image`: the Docker image you will build in Step 3.
- `sandbox.postgres`: remove this block if your tests do not need a database. When present, the sandbox starts an empty in-memory Postgres container and injects `DATABASE_URL` (`psycopg` driver), `REPROMEND_PG_URL`, and `REPROMEND_PG_HOST`, `_PORT`, `_USER`, `_PASSWORD`, and `_DB`.
- `sandbox.setup_commands`: commands executed before tests (e.g., migrations and seeds). Remove `alembic upgrade head` if you do not use Alembic.
- `sandbox.env`: extra environment variables passed to the application container during test runs.
- `agents[].owner_paths`: files the agent is allowed to read and modify, relative to the repo root (e.g., `app/inventory/**`).
- `agents[].read_only_context`: files the module depends on. The model only sees their public AST signatures.
- `agents[].test_commands`: `unit` (required), `contract` (optional), and `repro_dir` (where the agent writes the regression test).
- `agents[].lint_command`: optional linter command (must be installed inside the sandbox image).

See [`examples/erp/agent-scope.yaml`](examples/erp/agent-scope.yaml) for a full Postgres example and [`examples/demo/agent-scope.yaml`](examples/demo/agent-scope.yaml) for a minimal database-free setup.

Each agent also accepts `guidance`: up to 30 project-specific rules (up to 400 chars each) injected into test and patch prompts. [`docs/LICOES.md`](docs/LICOES.md) documents the built-in bug-pattern checklist every agent checks automatically.

```powershell
repromend validate-config    # validates agent-scope.yaml in the current directory (or pass --path)
repromend validate-config --json  # one JSON object for CI: agent names, or the errors; exit code 2 on failure
```

The daemon reloads `agent-scope.yaml` on every event, so editing it requires no restart.

### 3. Build the sandbox image and smoke-test without an LLM

The sandbox runs with no internet access. Your sandbox image must bundle your application dependencies, `pytest`, and any linters used by your commands (such as `ruff`). Your source code does **not** go into the image: on each run, ReproMend clones your repository at the incident commit and mounts it at `/workspace`. A `Dockerfile.sandbox` at the root of your app is all you need:

```dockerfile
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/workspace
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt pytest ruff
WORKDIR /workspace
```

```powershell
docker build -f Dockerfile.sandbox -t your-app-sandbox:dev .
```

Set `sandbox.base_image` to that tag and rebuild whenever dependencies change.

Because the sandbox clones from a Git commit, uncommitted changes are not visible inside it — commit your code and tests before running. (`agent-scope.yaml` is read from disk and does not need to be committed first.)

```powershell
repromend smoke .    # runs setup, lint, unit, and contract tests inside the sandbox with no LLM
```

`smoke` tests `HEAD` using the first agent in the file (or `--agent-name`). Your existing test suite must pass on clean code: that baseline is how the agent proves both the bug (RED) and the fix (GREEN).

### 4. Choose a model

ReproMend talks to models through [LiteLLM](https://docs.litellm.ai/docs/providers), supporting any LiteLLM provider. Always specify models as `provider/model` (default: `anthropic/claude-sonnet-5-5`).

| Where the model runs | Environment variables |
| :--- | :--- |
| Gemini API (validated end-to-end) | `LLM_MODEL=gemini/gemini-3.5-flash` and `GEMINI_API_KEY` |
| Anthropic or OpenAI API | `LLM_MODEL=anthropic/claude-sonnet-5-5` and `ANTHROPIC_API_KEY`, or `LLM_MODEL=openai/<model>` and `OPENAI_API_KEY` |
| Any other LiteLLM provider | `LLM_MODEL=<provider>/<model>` and the provider API key documented by LiteLLM |
| Ollama on your network | `LLM_MODEL=ollama_chat/<model>` and `LLM_API_BASE=http://<ip>:11434` |
| No LLM (manual mode) | `LLM_MODEL=manual/<name>`: writes `.prompt.md` files under `<state_dir>/llm/<event>/` and waits for `.response.json` next to them |

For example, in the terminal where you will run the daemon:

```powershell
$env:LLM_MODEL = "gemini/gemini-3.5-flash"
$env:GEMINI_API_KEY = "<your-key>"
```

Or configure the model and API key directly in the web panel under the **Connections** tab.

Prefer coding-capable models — very small models frequently fail structured output schemas.

Each LLM call defaults to a 300 s timeout (`REPROMEND_LLM_TIMEOUT_SECONDS`). On transient provider overload (503), rate limits (429), or internal errors (500), the daemon backs off and retries at 10 s, 30 s, and 90 s (`REPROMEND_LLM_RETRIES`, `REPROMEND_LLM_RETRY_WAIT_SECONDS`), logging each retry on the incident timeline.

The panel shows how many tokens ReproMend used this month (UTC), and warns when the provider refuses a call with a rate limit. Set `REPROMEND_MONTHLY_TOKEN_BUDGET` to also get a warning at 80% and 100% of your own limit; it only warns, cycles keep running. It counts what ReproMend spent, not the quota left in your provider account.

### 5. Start the daemon and open the panel

With ReproMend's `.venv` active and Docker running:

```powershell
repromend serve --repo "C:\path\to\your-app"   # web panel at http://127.0.0.1:8787/ui
```

- `--repo`: the root of your application's repository. Next time, plain `repromend serve` uses the same one. Without `--repo`, it looks at `REPROMEND_REPO_PATH`, then at the current folder if it has an `agent-scope.yaml`, then at the last application it served. Use `REPROMEND_SCOPE_FILE` for an `agent-scope.yaml` in another place.
- `--state-dir` (or `REPROMEND_STATE_DIR`): stores incidents, PR drafts, learned module memories, and panel settings. Defaults to `.repromend` inside the application, and each application keeps its own. If you only set `REPROMEND_REPO_PATH`, it is `.repromend` in the current folder. `repromend replay` finds the same folder. It holds the API keys saved in the panel, so ReproMend creates a `.gitignore` inside it and warns if Git would still pick up `settings.json`.
- `repromend serve --port 9000` changes the listening port (update `REPROMEND_DAEMON_URL` in Step 6 accordingly).

Health check: `Invoke-RestMethod http://127.0.0.1:8787/health` returns `status: ok`.

By default the daemon binds to `127.0.0.1` and serves loopback requests only. To accept events from another host or container, set a shared token (minimum 16 characters) on both the daemon and your app:

```powershell
$env:REPROMEND_TOKEN = python -c "import secrets; print(secrets.token_urlsafe(32))"
repromend serve --host 0.0.0.0                # refuses to bind to 0.0.0.0 without REPROMEND_TOKEN
```

When a token is configured, the web panel prompts for it once per browser tab. Settings saved in the **Connections** tab override environment variables and are stored in `settings.json` inside `REPROMEND_STATE_DIR` (outside Git), with secrets masked to their last 4 characters.

### 6. Plug the SDK into your ASGI app (FastAPI/Starlette)

Install the SDK into your application's Python environment:

```powershell
pip install "C:\path\to\repromend[sdk]"
```

```python
from fastapi import FastAPI
from repromend.sdk.middleware import ReproMendMiddleware

app = FastAPI()
app.add_middleware(
    ReproMendMiddleware,
    redact_fields=["ssn", "tax_id", "password", "access_token"],
)
```

Start your application from its repository root with the SDK enabled:

```powershell
cd C:\path\to\your-app
$env:REPROMEND_ENABLED = "true"
$env:REPROMEND_COMMIT_SHA = git rev-parse HEAD
uvicorn app.main:app --port 8000
```

- The middleware is inert unless `REPROMEND_ENABLED=true`. Recommended for development and staging environments (events carry stack traces and redacted request context).
- `REPROMEND_COMMIT_SHA` pins the exact commit running in your app so the sandbox reproduces against it (falls back to `HEAD`).
- `REPROMEND_DAEMON_URL` defaults to `http://127.0.0.1:8787/events`. Prefer `127.0.0.1` over `localhost` on Windows to avoid IPv6 lookup delays (the SDK times out after 2 s and logs a warning to `repromend.sdk` without impacting the HTTP response).
- `REPROMEND_TOKEN` must match the daemon's token when set.
- If your app does not start from the repository root, pass `app_root=r"C:\path\to\your-app"` to `ReproMendMiddleware` so stack-trace relative paths match `owner_paths`.

For scripts, queue consumers and scheduled jobs, call the SDK in the exception handler.
Start the worker from the repository root with the same environment variables as above.
No request context is attached. With no running event loop, the call waits for the send
attempt without changing the application's loop. With a running loop, a background
thread sends the event independently; normal process shutdown waits for the attempt.

```python
from repromend.sdk import capture_exception

try:
    process_next_job()
except Exception as exc:
    capture_exception(exc)
    raise
```

### 7. Your first incident

Trigger an unhandled exception in a route covered by an agent's `owner_paths`. Your app returns HTTP 500 as usual while the incident appears live in the panel. The agent builds the module context, prompts the model for a failing reproduction test (RED), then iterates on a fix until lint, reproduction, unit, and contract tests all pass (GREEN). Finally, it opens a GitHub PR (Step 8) or writes a local draft to `<state_dir>\pr_drafts\`, recording the learned invariant in `<state_dir>\memory\<agent>.md`.

### 8. Open Pull Requests on GitHub

Without GitHub credentials, validated fixes are saved locally under `<state_dir>\pr_drafts\`. To open real PRs, configure GitHub in the panel's **Connections** tab or export before `repromend serve`:

```powershell
$env:GITHUB_TOKEN = "<token>"
$env:GITHUB_REPO = "your-org/your-app"
$env:GITHUB_BASE_BRANCH = "main"    # default: main
```

- Fine-grained tokens require **Contents** and **Pull requests** (*Read and write*); classic tokens require the `repo` scope.
- Push your base branch commit to GitHub beforehand so the API can branch `repromend/<agent>/...` from it.
- If the GitHub API fails, the validated fix is never lost: ReproMend falls back to saving a local draft and logs the reason on the timeline.
- `REPROMEND_PR_DRY_RUN=true` forces local drafts even when GitHub credentials are configured.

### 9. Third-party outages and webhook alerts

Before waking an agent, the daemon triages the exception. If it originates from an external service outage, there is no code bug to fix: the incident is marked **external** with a diagnosis and recommended action, using zero LLM calls or sandbox containers. Built-in rules detect:

- HTTP client timeouts, connection refusals, and DNS failures (`httpx`, `requests`, `aiohttp`);
- HTTP 429 rate limits, 401/403 auth rejections, and 500/502/503/504 upstream errors;
- unreachable databases (`psycopg`, `asyncpg`, SQLAlchemy), including guidance for paused free-tier Supabase projects.

You can also declare custom services in `agent-scope.yaml`:

```yaml
external_services:
  - name: "Payment Gateway API"
    hosts: ["*.gateway.example.com"]
    action: "Check gateway status page and contact provider support."
  - name: "Gateway (daily quota)"
    message_contains: ["daily quota exceeded"]
    action: "Request a quota increase from the provider."
```

To receive notifications (via n8n, Make, Zapier, Slack/Telegram bridges, or your own webhook), configure `REPROMEND_ALERT_WEBHOOK_URL` (and optional `REPROMEND_ALERT_TOKEN` for `Authorization: Bearer <token>`) and test with:

```powershell
repromend alert-test
```

### Other commands

```powershell
repromend replay <event_id>     # re-runs a saved incident locally in your terminal (pass --open-pr to open a real PR)
repromend audit-pr --base main --head HEAD   # proactively audits PR changes per module before merge
```

Re-running an incident with `--open-pr` never fails on "branch already exists": if its PR is still open and touches a subset of the new patch's files, it updates that PR in place; otherwise it opens a new suffixed branch (`-2`, `-3`, ...) and leaves a note on the superseded open PR.

### Proactive PR mode via GitHub Webhook

Besides running `repromend audit-pr` via CLI or reusable GitHub Action ([`examples/proactive/`](examples/proactive/README.md)), the daemon can receive GitHub Pull Request webhooks directly at `POST /webhooks/github`:

1. Set `REPROMEND_GITHUB_WEBHOOK_SECRET` in the daemon environment (without it, `POST /webhooks/github` stays disabled and returns `404`).
2. Configure the webhook in your GitHub repository settings:
   - **Payload URL:** `https://<your-domain>/webhooks/github`
   - **Content type:** `application/json`
   - **Secret:** the exact same value as `REPROMEND_GITHUB_WEBHOOK_SECRET` (validated via HMAC-SHA256 in `X-Hub-Signature-256`; payloads are capped at 5 MB and do not use `REPROMEND_TOKEN`)
   - **Events:** select **Pull requests** only (`opened`, `synchronize`, and `reopened` trigger audits for agents with `proactive.enabled: true` and `proactive.trigger_on_pr: true`; `ping` returns `200`, other events return `202 ignored`)
3. Enable `proactive.enabled: true` on the desired agents in `agent-scope.yaml` and configure `GITHUB_REPO` (or via the panel) so webhooks from other repositories are ignored.
4. **Network exposure:** GitHub must reach the endpoint over the internet. Place the daemon behind an HTTPS reverse proxy that exposes **only** `/webhooks/github` — **never** expose the web panel (`/ui`, `/api/*`) or `/events` publicly.

### Receiving errors from Sentry

The daemon can also ingest error webhooks directly from Sentry (SaaS or self-hosted, via Integration Platform webhooks) at `POST /ingest/sentry`, without installing the ReproMend ASGI middleware:

1. Set `REPROMEND_SENTRY_WEBHOOK_SECRET` in the daemon environment to your Sentry integration's **Client Secret** (without it, `POST /ingest/sentry` stays disabled and returns `404`).
2. Point the Sentry integration's **Webhook URL** to `https://<your-domain>/ingest/sentry` and enable error or issue alert webhooks (`Sentry-Hook-Signature` is validated via HMAC-SHA256 over the raw body, capped at 5 MB).
3. Only events carrying an exception with a stack trace are processed; other Sentry webhook events return `202 ignored`. Before anything is written to disk, the daemon redacts sensitive headers/query/body fields, strips URL credentials/queries, masks personal data in messages and in the request, and rejects unsafe or absolute file paths.
4. **Network exposure:** If Sentry reaches the daemon over the internet, expose **only** `/ingest/sentry` behind an HTTPS reverse proxy — **never** expose `/ui`, `/api/*`, or `/events`.

See [`.env.example`](.env.example) for the complete list of environment variables.

### Running the daemon in Docker Compose

The root [`Dockerfile`](Dockerfile) and [`examples/erp/docker-compose.override.yml`](examples/erp/docker-compose.override.yml) run the daemon alongside your application in Docker Compose, spawning sandboxes via the host Docker socket (`/var/run/docker.sock`):

```powershell
docker compose up -d --build
docker compose exec repromend-daemon repromend smoke /workspace/repo
```

When running the daemon inside a container, mount `REPROMEND_WORK_DIR` (e.g., `/tmp/repromend-work`) at the **exact same absolute Linux path** on both the host and the daemon container so the host Docker daemon can mount sandbox clones into `/workspace`. Persist `/app/.repromend` with a volume if you want incidents, memories, and panel settings to survive `docker compose down`.

---

## Security

- Keep the daemon bound to `127.0.0.1` or protected by `REPROMEND_TOKEN` on a trusted network — it receives stack traces and displays module code in the panel.
- Affected module code is sent to your configured LLM provider. If source code cannot leave your network, use a local Ollama model or manual mode.
- **No fix is ever auto-merged:** every output is delivered as a Pull Request (or local draft) for human review.
- Query strings and URL credentials are stripped by the SDK before leaving the app. Alerts never include request bodies and mask common PII patterns (`REPROMEND_ALERT_DETAIL=masked` by default, or `minimal` to omit error messages completely).
- Exception messages and request payloads are untrusted external input: they enter prompts inside randomized nonce-delimited tags with headers stripped and bodies truncated. Prompt-injection patterns trigger a warning banner on the PR, and untrusted text in PR descriptions/comments is escaped so it cannot render links, images, HTML, or `@mentions`.
- Sandbox containers run unprivileged (`cap_drop=ALL`, `no-new-privileges`, `internal=True` network, host UID/GID on POSIX).

See [SECURITY.md](SECURITY.md) for full details and vulnerability reporting instructions.

## Known limitations

- Currently supports Python ASGI applications (FastAPI/Starlette) with `pytest` suites.
- Module context sent to the LLM is read from the repository working tree, whereas sandbox validation clones the exact `commit_sha` (or `head_sha` in proactive mode).
- Healing jobs run with bounded local concurrency (`REPROMEND_MAX_CONCURRENT_JOBS`, default `1`) without an external queue broker. Unfinished incidents from the last 24 h resume on daemon restart up to twice before marking an error.
- RED verification inspects pytest's failure summary rather than arbitrary stdout, but because generated tests execute inside the sandbox, human review of the generated test and patch in the PR remains the final security boundary.

---

## Documentation & Roadmaps (Portuguese)

- [Product Vision & Market Comparison](docs/VISION_AND_MARKET.md)
- [Technical Architecture (v0.2)](docs/ARCHITECTURE.md)
- [Pilot ERP Benchmark (5 Cases)](docs/ERP_BENCHMARK_CASES.md)
- [Bug-Pattern Checklist & Project Guidance](docs/LICOES.md)
- [Web Panel Guide](docs/panel.md)
- [Master Roadmap & Future Stages](docs/ROADMAP.md)

---

## Author & License

Created and maintained by **Vitor Alberto Boarreto** — [@Boarreto](https://github.com/Boarreto).

Distributed under the **MIT** License. See [LICENSE](LICENSE) for details.

> **Disclaimer:** ReproMend is provided **"AS IS"**, without warranty of any kind, express or implied. It runs code written by a language model and can open Pull Requests in your repository: review every change before merging. The authors are not liable for any damage arising from its use.
