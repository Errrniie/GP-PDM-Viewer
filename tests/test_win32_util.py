"""Read-only checks of pdm_viewer.win32_util. Never raises a real window to the front."""

from __future__ import annotations

import sys

import pytest

from pdm_viewer import win32_util

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")


def test_explorer_is_found():
    pids = win32_util.find_process_ids("explorer.exe")
    assert pids and all(isinstance(p, int) and p > 0 for p in pids)


def test_case_insensitive():
    assert set(win32_util.find_process_ids("EXPLORER.EXE")) == set(win32_util.find_process_ids("explorer.exe"))


def test_python_itself_found():
    import os

    assert os.getpid() in win32_util.find_process_ids(os.path.basename(sys.executable))


def test_nonexistent_exe():
    assert win32_util.find_process_ids("definitely-not-a-process-xyz.exe") == []
    assert win32_util.is_process_running("definitely-not-a-process-xyz.exe") is False


@pytest.mark.parametrize("bad", ["", None, "   ", "a" * 5000, "x\x00y", 123])
def test_find_never_raises(bad):
    result = win32_util.find_process_ids(bad)  # type: ignore[arg-type]
    assert isinstance(result, list)


def test_top_level_windows_bad_input():
    assert win32_util.top_level_windows([]) == []
    assert win32_util.top_level_windows([-1, 0, 2**31]) == []
    assert isinstance(win32_util.top_level_windows([1]), list)


@pytest.mark.parametrize("hwnd", [0, -1, 1, 0xDEADBEEF, 2**63, -(2**31)])
def test_bring_to_front_bad_handles_return_false(hwnd):
    # Invalid handles only: IsWindow() rejects them before any window is touched.
    assert win32_util.bring_window_to_front(hwnd) is False


def test_activate_without_windows_is_false():
    assert win32_util.activate_process_window([]) is False
    assert win32_util.activate_process_window([0]) is False
