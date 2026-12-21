# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Issue forms: um formulário de bug e um de ideia, sem duplicados (#44)."""

from pathlib import Path

import yaml

TEMPLATES = Path(__file__).resolve().parents[1] / ".github" / "ISSUE_TEMPLATE"


def _form(name: str) -> dict:
    return yaml.safe_load((TEMPLATES / name).read_text(encoding="utf-8"))


def _field_ids(form: dict) -> list[str]:
    return [field["id"] for field in form["body"] if "id" in field]


def test_issue_templates_are_not_duplicated() -> None:
    names = {path.name for path in TEMPLATES.iterdir() if path.is_file()}
    assert names == {"bug.yml", "ideia.yml", "config.yml"}


def test_bug_form_asks_operating_system() -> None:
    form = _form("bug.yml")
    ids = _field_ids(form)
    assert len(ids) == len(set(ids))
    sistema = next(field for field in form["body"] if field.get("id") == "sistema")
    assert sistema["type"] == "dropdown"
    assert sistema["attributes"]["options"] == [
        "Windows (PowerShell)",
        "Linux",
        "macOS",
        "Docker container",
    ]


def test_idea_form_asks_area() -> None:
    form = _form("ideia.yml")
    ids = _field_ids(form)
    assert len(ids) == len(set(ids))
    area = next(field for field in form["body"] if field.get("id") == "area")
    assert area["type"] == "dropdown"
    assert "Web Panel (/ui)" in area["attributes"]["options"]
