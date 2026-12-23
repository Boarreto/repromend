# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""Testes da CLI `repromend validate-config` (erros sem traceback)."""

import json
from pathlib import Path

from typer.testing import CliRunner

from repromend.daemon import cli

VALID_CONFIG = (
    "version: 1\n"
    "agents:\n"
    "  - name: estoque\n"
    "    owner_paths: ['app/estoque/**']\n"
    "    test_commands: {unit: 'pytest'}\n"
)


def _validate(path: Path):
    return CliRunner().invoke(cli.app, ["validate-config", "--path", str(path)])


def test_validate_config_missing_file_exits_2_without_traceback(tmp_path: Path) -> None:
    result = _validate(tmp_path / "does-not-exist.yaml")

    assert result.exit_code == 2
    assert "não encontrado" in result.output
    assert "Traceback" not in result.output


def test_validate_config_broken_yaml_exits_2_without_traceback(tmp_path: Path) -> None:
    path = tmp_path / "agent-scope.yaml"
    path.write_text("agents: [\n", encoding="utf-8")

    result = _validate(path)

    assert result.exit_code == 2
    assert "YAML inválido" in result.output
    assert "Traceback" not in result.output


def test_validate_config_missing_field_names_the_field(tmp_path: Path) -> None:
    path = tmp_path / "agent-scope.yaml"
    path.write_text(
        "version: 1\nagents:\n  - name: estoque\n    test_commands: {unit: 'pytest'}\n",
        encoding="utf-8",
    )

    result = _validate(path)

    assert result.exit_code == 2
    assert "agents.0.owner_paths: campo obrigatório" in result.output
    assert "Traceback" not in result.output


def test_validate_config_valid_config_exits_0(tmp_path: Path) -> None:
    path = tmp_path / "agent-scope.yaml"
    path.write_text(VALID_CONFIG, encoding="utf-8")

    result = _validate(path)

    assert result.exit_code == 0
    assert "Configuração válida: 1 agente(s)" in result.output


def test_smoke_and_replay_missing_scope_file_exit_2(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.yaml"
    runner = CliRunner()

    smoke = runner.invoke(cli.app, ["smoke", str(tmp_path), "--scope-file", str(missing)])
    replay = runner.invoke(
        cli.app, ["replay", "evento-1", "--repo-path", str(tmp_path), "--scope-file", str(missing)]
    )

    assert smoke.exit_code == 2
    assert replay.exit_code == 2
    assert "Traceback" not in smoke.output
    assert "Traceback" not in replay.output


def test_validate_config_utf16_file_exits_2_without_traceback(tmp_path: Path) -> None:
    path = tmp_path / "agent-scope.yaml"
    path.write_text(VALID_CONFIG, encoding="utf-16")

    result = _validate(path)

    assert result.exit_code == 2
    assert "não está em UTF-8" in result.output
    assert str(path) in result.output
    assert "Traceback" not in result.output


def test_validate_config_windows1252_file_exits_2_without_traceback(
    tmp_path: Path,
) -> None:
    path = tmp_path / "agent-scope.yaml"
    path.write_text("# configuração\n" + VALID_CONFIG, encoding="cp1252")

    result = _validate(path)

    assert result.exit_code == 2
    assert "não está em UTF-8" in result.output
    assert "Traceback" not in result.output


def test_validate_config_utf8_accented_file_exits_0(tmp_path: Path) -> None:
    path = tmp_path / "agent-scope.yaml"
    path.write_text("# configuração\n" + VALID_CONFIG, encoding="utf-8")

    result = _validate(path)

    assert result.exit_code == 0
    assert "Configuração válida: 1 agente(s)" in result.output


def _validate_json(path: Path):
    return CliRunner().invoke(cli.app, ["validate-config", "--path", str(path), "--json"])


def test_validate_config_json_valid_config(tmp_path: Path) -> None:
    path = tmp_path / "agent-scope.yaml"
    path.write_text(VALID_CONFIG, encoding="utf-8")

    result = _validate_json(path)

    assert result.exit_code == 0
    assert json.loads(result.output) == {
        "ok": True,
        "path": str(path),
        "agents": ["estoque"],
        "errors": [],
    }


def test_validate_config_json_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "does-not-exist.yaml"

    result = _validate_json(path)

    assert result.exit_code == 2
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["path"] == str(path)
    assert len(payload["errors"]) == 1
    assert "não encontrado" in payload["errors"][0]
    assert result.output.isascii()
    assert "Traceback" not in result.output


def test_validate_config_json_broken_yaml(tmp_path: Path) -> None:
    path = tmp_path / "agent-scope.yaml"
    path.write_text("agents: [\n", encoding="utf-8")

    result = _validate_json(path)

    assert result.exit_code == 2
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["path"] == str(path)
    assert len(payload["errors"]) == 1
    assert "YAML inválido" in payload["errors"][0]
    assert "Traceback" not in result.output


def test_validate_config_json_missing_field(tmp_path: Path) -> None:
    path = tmp_path / "agent-scope.yaml"
    path.write_text(
        "version: 1\nagents:\n  - name: estoque\n    test_commands: {unit: 'pytest'}\n",
        encoding="utf-8",
    )

    result = _validate_json(path)

    assert result.exit_code == 2
    assert json.loads(result.output) == {
        "ok": False,
        "path": str(path),
        "errors": ["agents.0.owner_paths: campo obrigatório"],
    }
