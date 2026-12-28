# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""macOS coverage must not gate merges, but must not disappear either."""

import tomllib
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"


def test_required_ci_does_not_wait_on_macos_runners() -> None:
    ci = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    assert "macos" not in ci
    assert "windows-latest" in ci


def test_macos_suite_runs_on_a_schedule_and_can_fail() -> None:
    macos = (WORKFLOWS / "macos.yml").read_text(encoding="utf-8")
    assert "schedule:" in macos
    assert "workflow_dispatch:" in macos
    assert "runs-on: macos-latest" in macos
    assert "python -m pytest -q" in macos
    # A real failure stays visible instead of being swallowed.
    assert "continue-on-error:" not in macos


def test_pre_commit_ruff_matches_dev_extra() -> None:
    root = WORKFLOWS.parent.parent
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    pins = [
        requirement.removeprefix("ruff==")
        for requirement in pyproject["project"]["optional-dependencies"]["dev"]
        if requirement.startswith("ruff==")
    ]
    assert len(pins) == 1, "Ruff must have exactly one pinned dev version"
    config = yaml.safe_load((root / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    ruff = next(
        repo
        for repo in config["repos"]
        if repo["repo"] == "https://github.com/astral-sh/ruff-pre-commit"
    )
    assert ruff["rev"] == f"v{pins[0]}"
    assert {"ruff-check", "ruff-format"} <= {hook["id"] for hook in ruff["hooks"]}
