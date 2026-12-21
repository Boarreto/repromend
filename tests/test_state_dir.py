# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""A pasta de estado guarda chaves e não pode entrar num commit da aplicação."""

import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from repromend.daemon import api, cli, state_dir
from repromend.daemon.settings import SettingsStore
from repromend.daemon.state_dir import protect_state_dir, state_problem


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, timeout=30
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "minha app"
    path.mkdir()
    _git(path, "init", "-q")
    return path


def _save_key(state: Path) -> None:
    SettingsStore(state / "settings.json").update({"llm_api_key": "chave-falsa-1234"})


def test_git_add_does_not_pick_up_the_state_folder(repo: Path) -> None:
    state = repo / ".repromend"
    protect_state_dir(state)
    _save_key(state)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    assert _git(repo, "ls-files").split() == ["app.py"]
    assert state_problem(state) is None


def test_folder_from_an_older_version_is_protected_too(repo: Path) -> None:
    state = repo / ".repromend"
    _save_key(state)
    (state / "events").mkdir()
    (state / "state.db-wal").write_bytes(b"")
    problem = state_problem(state)
    assert problem and "não ignora" in problem["message"]
    protect_state_dir(state)
    assert state_problem(state) is None


def test_existing_gitignore_is_kept(repo: Path) -> None:
    state = repo / ".repromend"
    state.mkdir()
    (state / ".gitignore").write_text("events/\n", encoding="utf-8")
    protect_state_dir(state)
    assert (state / ".gitignore").read_text(encoding="utf-8") == "events/\n"
    assert state_problem(state)


def test_folder_with_other_files_is_left_alone(repo: Path) -> None:
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    protect_state_dir(repo)
    assert not (repo / ".gitignore").exists()
    assert state_problem(repo)


def test_tracked_settings_file_gives_a_command_that_fixes_it(repo: Path) -> None:
    state = repo / ".repromend"
    _save_key(state)
    _git(repo, "add", ".")
    protect_state_dir(state)
    problem = state_problem(state)
    assert problem and "rastreando" in problem["message"]
    assert "chave-falsa" not in str(problem)
    assert f'git -C "{state.resolve()}" rm --cached settings.json' in problem["action"]
    _git(state, "rm", "-q", "--cached", "settings.json")
    assert state_problem(state) is None
    assert (state / "settings.json").is_file()


def test_no_warning_outside_a_repository_or_without_git(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    assert state_problem(tmp_path) is None

    def missing(*_: Any, **__: Any) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(state_dir.subprocess, "run", missing)
    assert state_problem(repo) is None


def test_unwritable_folder_does_not_stop_the_daemon(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocked = tmp_path / "arquivo"
    blocked.write_text("", encoding="utf-8")
    protect_state_dir(blocked / "estado")
    assert "gitignore" in caplog.text


def test_panel_and_terminal_show_the_warning(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = repo / ".repromend"
    _save_key(state)
    _git(repo, "add", ".")
    monkeypatch.delenv("REPROMEND_TOKEN", raising=False)
    monkeypatch.setattr(api, "STATE_DIR", state)
    monkeypatch.setattr(api, "_state_cache", {"at": None, "value": None})
    monkeypatch.setattr(
        api, "_docker_status", lambda: {"ok": True, "version": "x", "sandbox_containers": 0}
    )
    client = TestClient(api.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 50000))
    assert "rastreando" in client.get("/api/status").json()["state_problem"]["message"]

    monkeypatch.setattr(cli.uvicorn, "run", lambda *_, **__: None)
    monkeypatch.setenv("REPROMEND_STATE_DIR", str(state))
    result = CliRunner().invoke(cli.app, ["serve"])
    assert result.exit_code == 0
    assert "rastreando" in result.output and "rm --cached" in result.output
