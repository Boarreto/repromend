# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Vitor Alberto Boarreto
# Provided "AS IS", without warranty of any kind. See LICENSE.
"""O LiteLLM leva vários segundos para importar: só pode entrar quando o modelo é chamado."""

import os
import subprocess
import sys
from pathlib import Path


def test_cli_and_daemon_start_without_litellm(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "import repromend.daemon.cli, repromend.daemon.api\n"
        "assert 'litellm' not in sys.modules, 'litellm importado ao iniciar'\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "REPROMEND_STATE_DIR": str(tmp_path / "state")},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
