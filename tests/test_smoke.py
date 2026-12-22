"""The application starts and quits cleanly in --smoke mode."""

import os
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VENV_PYTHON = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"


def test_main_smoke():
    python = VENV_PYTHON if VENV_PYTHON.is_file() else Path(sys.executable)
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    result = subprocess.run(
        [str(python), "-m", "pdm_viewer.main", "--smoke"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def _run(*args: str, env_extra: dict[str, str] | None = None, tmp_path=None) -> subprocess.CompletedProcess:
    python = VENV_PYTHON if VENV_PYTHON.is_file() else Path(sys.executable)
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    if tmp_path is not None:
        env["PDM_VIEWER_CONFIG"] = str(tmp_path / "settings.json")
    env.update(env_extra or {})
    return subprocess.run(
        [str(python), "-m", "pdm_viewer.main", *args],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_main_smoke_with_file(tmp_path):
    result = _run("tests/fixtures/asm_demo.step", "--smoke", tmp_path=tmp_path)
    assert result.returncode == 0, result.stderr


def test_main_smoke_bad_file_exits_2(tmp_path):
    bad = tmp_path / "bad.step"
    bad.write_text("not step", encoding="utf-8")
    result = _run(str(bad), "--smoke", tmp_path=tmp_path)
    assert result.returncode == 2, result.stderr


def test_main_screenshot_offscreen_exits_3(tmp_path):
    # No OpenGL view exists on the offscreen platform, so the screenshot cannot be written.
    result = _run("tests/fixtures/box.step", "--screenshot", str(tmp_path / "s.png"), tmp_path=tmp_path)
    assert result.returncode == 3, result.stderr


def test_main_repo_flag_and_window_screenshot(tmp_path):
    shot = tmp_path / "window.png"
    result = _run(
        "tests/fixtures/asm_demo.step", "--repo", "tests/fixtures", "--window-screenshot", str(shot), "--smoke",
        tmp_path=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert shot.is_file() and shot.stat().st_size > 1000
    # --repo is for the session only: nothing was saved.
    assert not (tmp_path / "settings.json").exists()


def test_main_missing_repo_does_not_crash(tmp_path):
    result = _run("--repo", str(tmp_path / "nope"), "--smoke", tmp_path=tmp_path)
    assert result.returncode == 0, result.stderr
