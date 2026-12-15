# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from repromend.daemon import api
from repromend.daemon.orchestrator.loop import HealingOutcome
from repromend.daemon.patch_diff import diff_hunks, patch_diff
from repromend.daemon.storage import EventStore
from repromend.schemas.events import ErrorEvent

SOURCE = "app/estoque/service.py"
TEST = "app/a_test_repro.py"
BEFORE = "".join(f"linha {n}\n" for n in range(1, 21))
AFTER = BEFORE.replace("linha 10\n", "linha dez\nlinha extra\n")


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=teste", "-c", "user.email=teste@exemplo.test"]
    done = subprocess.run(
        ["git", "-C", str(repo), *identity, *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / SOURCE).parent.mkdir(parents=True)
    (root / SOURCE).write_text(BEFORE, encoding="utf-8", newline="\n")
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    return root


def test_only_changed_lines_with_context_and_numbers() -> None:
    [hunk] = diff_hunks(BEFORE, AFTER)
    assert [(line["type"], line["old"], line["new"], line["text"]) for line in hunk] == [
        ("same", 7, 7, "linha 7"),
        ("same", 8, 8, "linha 8"),
        ("same", 9, 9, "linha 9"),
        ("del", 10, None, "linha 10"),
        ("add", None, 10, "linha dez"),
        ("add", None, 11, "linha extra"),
        ("same", 11, 12, "linha 11"),
        ("same", 12, 13, "linha 12"),
        ("same", 13, 14, "linha 13"),
    ]


def test_windows_line_endings_are_not_a_change() -> None:
    assert diff_hunks(BEFORE.replace("\n", "\r\n"), BEFORE) == []


def test_compares_with_the_commit_of_the_error_not_the_current_file(repo: Path) -> None:
    commit = _git(repo, "rev-parse", "HEAD")
    (repo / SOURCE).write_text(AFTER, encoding="utf-8", newline="\n")
    _git(repo, "commit", "-q", "-am", "corrigido depois")

    result = patch_diff(repo, commit, {TEST: "def test(): ...\n", SOURCE: AFTER}, TEST)

    assert result["commit"] == commit
    source, test = result["files"]  # o teste vem por último, mesmo antes na ordem alfabética
    assert (source["path"], source["added"], source["removed"]) == (SOURCE, 2, 1)
    assert not source["is_new"]
    assert (test["path"], test["is_new"], test["is_test"]) == (TEST, True, True)
    assert (test["added"], test["removed"]) == (1, 0)


def test_unsafe_paths_are_left_out(repo: Path) -> None:
    assert patch_diff(repo, "HEAD", {"../fora.py": "x\n", "C:/fora.py": "x\n"})["files"] == []


@pytest.fixture
def client(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(api, "REPO_PATH", repo)
    monkeypatch.setattr(api, "event_store", EventStore(tmp_path / "state"))
    monkeypatch.delenv("REPROMEND_TOKEN", raising=False)
    return TestClient(api.app, base_url="http://127.0.0.1:8787", client=("127.0.0.1", 50000))


def _incident(commit_sha: str, patches: dict[str, str], event_id: str = "evt1") -> None:
    api.event_store.save_event(
        ErrorEvent(
            event_id=event_id,
            fingerprint="fp",
            exception_type="ZeroDivisionError",
            exception_message="division by zero",
            culprit_file=SOURCE,
            culprit_function="cobertura",
            commit_sha=commit_sha,
            frames=[],
        )
    )
    outcome = HealingOutcome(status="fixed", iterations_used=1, patches=patches)
    api.event_store.save_outcome(event_id, "estoque", outcome)


def test_endpoint_returns_the_diff(client: TestClient) -> None:
    _incident("HEAD", {SOURCE: AFTER})
    response = client.get("/api/incidents/evt1/diff")
    assert response.status_code == 200
    assert response.json()["files"][0]["path"] == SOURCE


def test_endpoint_explains_what_is_missing(client: TestClient) -> None:
    assert client.get("/api/incidents/evt1/diff").status_code == 404
    _incident("HEAD", {}, "sem-correcao")
    assert client.get("/api/incidents/sem-correcao/diff").status_code == 404
    _incident("a1b2c3d4e5f6", {SOURCE: AFTER}, "sem-commit")
    response = client.get("/api/incidents/sem-commit/diff")
    assert response.status_code == 409
    assert "commit" in response.json()["detail"]


def test_endpoint_needs_the_token(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _incident("HEAD", {SOURCE: AFTER})
    monkeypatch.setenv("REPROMEND_TOKEN", "t" * 40)
    assert client.get("/api/incidents/evt1/diff").status_code == 401
