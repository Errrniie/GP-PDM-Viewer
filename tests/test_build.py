"""The packaged executable (built by build.bat) starts and loads an assembly.

Skipped unless dist/PDMViewer/PDMViewer-debug.exe exists. This test never builds anything;
run build.bat first (and again after code changes, or this tests a stale build).
"""

import os
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEBUG_EXE = PROJECT_ROOT / "dist" / "PDMViewer" / "PDMViewer-debug.exe"


@pytest.mark.skipif(not DEBUG_EXE.exists(), reason="no build (run build.bat)")
def test_packaged_exe_smoke_with_assembly(tmp_path):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PDM_VIEWER_CONFIG=str(tmp_path / "settings.json"))
    result = subprocess.run(
        [str(DEBUG_EXE), str(PROJECT_ROOT / "tests" / "fixtures" / "asm_demo.step"), "--smoke"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
