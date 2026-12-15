# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""`repromend serve` acha a aplicação sem depender das variáveis do terminal."""

import json
import os
from pathlib import Path

import pytest
from click.testing import Result
from typer.testing import CliRunner

from repromend.daemon import cli, workspace
from repromend.daemon.workspace import REPO_ENV, STATE_ENV, remember, resolve_workspace


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str | None, str | None]]:
    """As duas variáveis no momento em que o daemon subiria."""
    seen: list[tuple[str | None, str | None]] = []

    def run(*_: object, **__: object) -> None:
        seen.append((os.getenv(REPO_ENV), os.getenv(STATE_ENV)))

    monkeypatch.setattr(cli.uvicorn, "run", run)
    monkeypatch.delenv("REPROMEND_TOKEN", raising=False)
    monkeypatch.delenv("REPROMEND_SCOPE_FILE", raising=False)
    return seen


@pytest.fixture
def elsewhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "outra pasta"
    folder.mkdir()
    monkeypatch.chdir(folder)
    return folder


def _app(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    (repo / "agent-scope.yaml").write_text("version: 1\nagents: []\n", encoding="utf-8")
    return repo.resolve()


def _serve(monkeypatch: pytest.MonkeyPatch, *args: str) -> Result:
    # Terminal novo: nada do que o comando anterior definiu.
    monkeypatch.delenv(REPO_ENV, raising=False)
    monkeypatch.delenv(STATE_ENV, raising=False)
    return CliRunner().invoke(cli.app, ["serve", *args])


def test_serve_remembers_the_last_application(
    tmp_path: Path,
    elsewhere: Path,
    started: list[tuple[str | None, str | None]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _app(tmp_path, "minha app")
    assert _serve(monkeypatch, "--repo", str(repo)).exit_code == 0
    again = _serve(monkeypatch)
    expected = (str(repo), str(repo / ".repromend"))
    assert started == [expected, expected]
    assert str(repo) in again.output and "última vez" in again.output
    assert not (elsewhere / ".repromend").exists()


def test_each_application_keeps_its_own_state(
    tmp_path: Path,
    elsewhere: Path,
    started: list[tuple[str | None, str | None]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second, custom = _app(tmp_path, "a"), _app(tmp_path, "b"), tmp_path / "estado-a"
    _serve(monkeypatch, "--repo", str(first), "--state-dir", str(custom))
    _serve(monkeypatch, "--repo", str(second))
    _serve(monkeypatch, "--repo", str(first))
    states = [state for _, state in started]
    assert states == [str(custom.resolve()), str(second / ".repromend"), str(custom.resolve())]


def test_order_option_environment_current_folder_last(
    tmp_path: Path, elsewhere: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    option, env, current, last = (_app(tmp_path, n) for n in ("opcao", "env", "atual", "ultima"))
    remember(resolve_workspace(last))
    assert (resolve_workspace().repo, resolve_workspace().source) == (last, "última vez")
    monkeypatch.chdir(current)
    assert (resolve_workspace().repo, resolve_workspace().source) == (current, "pasta atual")
    monkeypatch.setenv(REPO_ENV, str(env))
    assert (resolve_workspace().repo, resolve_workspace().source) == (env, "ambiente")
    assert (resolve_workspace(option).repo, resolve_workspace(option).source) == (option, "opção")


def test_environment_alone_works_as_before(
    tmp_path: Path, elsewhere: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _app(tmp_path, "app")
    monkeypatch.setenv(REPO_ENV, str(repo))
    assert resolve_workspace().state_dir == (elsewhere / ".repromend").resolve()
    monkeypatch.setenv(STATE_ENV, str(tmp_path / "estado"))
    assert resolve_workspace().state_dir == (tmp_path / "estado").resolve()


def test_option_with_a_typo_stops_before_the_daemon(
    tmp_path: Path, started: list[tuple[str | None, str | None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _serve(monkeypatch, "--repo", str(tmp_path / "nao-existe"))
    assert result.exit_code == 2 and "não existe" in result.output
    assert started == [] and not workspace.memory_file().exists()


def test_application_that_was_deleted_is_not_used(tmp_path: Path, elsewhere: Path) -> None:
    repo = _app(tmp_path, "app")
    remember(resolve_workspace(repo))
    (repo / "agent-scope.yaml").unlink()
    repo.rmdir()
    assert resolve_workspace().source == "padrão"


@pytest.mark.parametrize("content", ["{", "[]", '{"last": 1, "apps": []}', '{"apps": {"a": 1}}'])
def test_broken_memory_file_is_ignored_and_rewritten(
    tmp_path: Path, elsewhere: Path, content: str
) -> None:
    workspace.memory_file().write_text(content, encoding="utf-8")
    assert resolve_workspace().source == "padrão"
    repo = _app(tmp_path, "app")
    remember(resolve_workspace(repo))
    assert json.loads(workspace.memory_file().read_text(encoding="utf-8")) == {
        "last": str(repo),
        "apps": {str(repo): str(repo / ".repromend")},
    }


def test_home_without_permission_does_not_stop_the_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = tmp_path / "arquivo"
    blocked.write_text("", encoding="utf-8")
    monkeypatch.setattr(workspace, "memory_file", lambda: blocked / "x" / "apps.json")
    remember(resolve_workspace(_app(tmp_path, "app")))


def test_replay_uses_the_same_application(
    tmp_path: Path, elsewhere: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _app(tmp_path, "app")
    remember(resolve_workspace(repo))
    seen: list[Path] = []

    class Store:
        def __init__(self, state_dir: Path) -> None:
            seen.append(state_dir)
            raise SystemExit(0)

    monkeypatch.setattr(cli, "EventStore", Store)
    (repo / "agent-scope.yaml").write_text(
        "version: 1\nagents:\n  - name: a\n    owner_paths: ['app/**']\n"
        "    test_commands: {unit: pytest}\n",
        encoding="utf-8",
    )
    CliRunner().invoke(cli.app, ["replay", "evento-1"])
    assert seen == [repo / ".repromend"]
