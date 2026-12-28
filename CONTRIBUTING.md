# Contributing to ReproMend

<p align="center"><strong>English</strong> · <a href="CONTRIBUTING.pt-BR.md">Português (Brasil)</a></p>

Thank you for your interest in improving **ReproMend**. This project is built around clean code, typed contracts, and strict isolation between the agent and the target application.

## Local setup

```bash
git clone https://github.com/Boarreto/repromend.git
cd repromend
python -m venv .venv
source .venv/bin/activate  # or .\.venv\Scripts\Activate.ps1 on Windows
pip install -e ".[sdk,daemon,dev]"
ruff check .
mypy src
pytest -q --cov=repromend
node scripts/check_panel.mjs   # only if you changed the panel
```

The `pytest` suite does not need Docker, a browser, or a model; to see the full cycle, follow the [demo](examples/demo/README.md). Optional: `pip install pre-commit && pre-commit install` runs lint before each commit.

If you changed the panel (`/ui`), also run the browser tests (they are outside the default `pytest -q` collection):

```bash
pip install -e ".[sdk,daemon,dev,panel]"
playwright install chromium
pytest -q tests/panel
```

### Updating Ruff

The Ruff version is pinned in the `dev` extra of `pyproject.toml`, so that CI and your machine format the code the same way. To update it, change the pinned version and the Ruff hook revision in `.pre-commit-config.yaml` together, reinstall with `pip install -e ".[sdk,daemon,dev]"`, run `ruff format .` and `ruff check .`, and make a single commit with the new version and the reformatted files.

## What runs on your PR

Every PR, including from a fork, goes through the same checks. They run without access to secrets and with read-only permissions.

| Check | What it verifies |
| :--- | :--- |
| **Lint, types, and panel** | `ruff check`, `mypy src`, and the panel's JavaScript syntax |
| **Tests** | `pytest` on Ubuntu (Python 3.11 to 3.14) and Windows (Python 3.12), with at least 80% coverage. macOS (Python 3.12) runs in a daily workflow, outside the PR checks |
| **Panel** | `pytest -q tests/panel` in Chromium via Playwright (layout, routes, filters, pagination, and themes) |
| **Package** | the wheel builds, passes `twine check`, and installs in an empty environment |
| **Demo** | the demo tests and `repromend smoke` in the Docker sandbox |
| **Security** | CodeQL, `pip-audit`, and review of new dependencies (a high-severity vulnerability or a GPL/AGPL license blocks the PR) |

Merging only happens with the **CI ok** check green and the maintainer's review. On your first contribution, GitHub asks for the maintainer's approval before running the workflows; it is normal for the PR to sit for a few minutes waiting for that.

## Architecture guidelines for PRs

1. **Mandatory decoupling:** Never add project/ERP-specific logic to the core package. All customization must happen through `agent-scope.yaml` or pluggable adapters.
2. **Security before convenience:** Agent patches must never bypass `_validate_guardrails`, must never have `auto_merge=True` by default, and the sandbox must keep its network isolated (`internal=True`) by default.
3. **Explicit contracts:** Every LLM input/output, event, or configuration must be modeled with Pydantic v2.
4. **Commit hygiene:** Run the setup commands above before opening the Pull Request; a PR with a new test for what changed gets reviewed faster. Use Conventional Commits messages (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`).

## Where to contribute

See the [Master Roadmap](docs/ROADMAP.md) and the individual roadmaps in `docs/roadmaps/` to choose open deliverables from the next phases.
