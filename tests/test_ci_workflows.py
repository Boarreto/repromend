# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""macOS coverage must not gate merges, but must not disappear either."""

from pathlib import Path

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
