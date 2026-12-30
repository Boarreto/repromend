# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.

"""A versão sai de um lugar só; o que não dá para derivar dela é conferido aqui."""

import os
import subprocess
import sys
from pathlib import Path

from repromend import __version__
from repromend.daemon import api

ROOT = Path(__file__).parents[1]


def test_api_reports_the_package_version() -> None:
    assert api.health()["version"] == api.app.version == __version__


def test_panel_and_docs_show_the_current_version() -> None:
    panel = (ROOT / "src/repromend/daemon/ui/index.html").read_text(encoding="utf-8")
    assert f'<span class="brand-version">v{__version__}</span>' in panel
    for readme in ("README.md", "README.pt-BR.md"):
        assert f"## Status — v{__version__}," in (ROOT / readme).read_text(encoding="utf-8")


def test_cli_version_does_not_import_litellm() -> None:
    code = (
        "import sys\n"
        "from repromend.daemon.cli import app\n"
        "sys.argv = ['repromend', '--version']\n"
        "try:\n"
        "    app()\n"
        "except SystemExit as exc:\n"
        "    assert exc.code in (0, None), exc.code\n"
        "assert 'litellm' not in sys.modules, 'litellm was imported by --version'\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert __version__ in result.stdout


def test_daemon_health_does_not_import_litellm(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "from fastapi.testclient import TestClient\n"
        "from repromend.daemon import api\n"
        "with TestClient(api.app) as client:\n"
        "    resp = client.get('/health')\n"
        "assert resp.status_code == 200, resp.text\n"
        "assert 'litellm' not in sys.modules, 'litellm was imported by /health'\n"
    )
    env = {**os.environ, "REPROMEND_STATE_DIR": str(tmp_path / "state")}
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
