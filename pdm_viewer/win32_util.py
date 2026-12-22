"""Small Win32 helpers for the external-application launchers (plan v2 items 4 and 5).

Process lookup (Toolhelp snapshot) and window activation (``user32``) through
``ctypes``, so no pywin32 is needed for them. No Qt imports allowed here.

Every function is safe to call on a non-Windows system or when a call fails:
it returns an empty list / ``False`` instead of raising. Nothing here starts
a process.
"""

from __future__ import annotations

import ctypes
import logging
import sys
from collections.abc import Iterable

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"

_TH32CS_SNAPPROCESS = 0x00000002
_MAX_PATH = 260
_GW_OWNER = 4
_SW_SHOW = 5
_SW_RESTORE = 9
_ASFW_ANY = 0xFFFFFFFF

if IS_WINDOWS:
    from ctypes import wintypes

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * _MAX_PATH),
        ]

    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _kernel32():
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k.Process32FirstW.restype = wintypes.BOOL
        k.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k.Process32NextW.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL
        return k

    def _user32():
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
        u.EnumWindows.restype = wintypes.BOOL
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsWindowVisible.restype = wintypes.BOOL
        u.IsWindow.argtypes = [wintypes.HWND]
        u.IsWindow.restype = wintypes.BOOL
        u.IsIconic.argtypes = [wintypes.HWND]
        u.IsIconic.restype = wintypes.BOOL
        u.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetWindow.restype = wintypes.HWND
        u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u.GetWindowTextLengthW.restype = ctypes.c_int
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.ShowWindow.restype = wintypes.BOOL
        u.SetForegroundWindow.argtypes = [wintypes.HWND]
        u.SetForegroundWindow.restype = wintypes.BOOL
        u.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
        u.AllowSetForegroundWindow.restype = wintypes.BOOL
        return u


def find_process_ids(exe_name: str) -> list[int]:
    """Process ids of running processes whose image name equals ``exe_name`` (case-insensitive).

    ``find_process_ids("SLDWORKS.exe")`` -> ``[12345]`` or ``[]``. Never raises: a
    non-string or empty ``exe_name`` gives ``[]``.
    """
    if not IS_WINDOWS or not isinstance(exe_name, str) or not exe_name:
        return []
    target = exe_name.lower()
    pids: list[int] = []
    try:
        k = _kernel32()
        snap = k.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if not snap or snap == ctypes.c_void_p(-1).value:
            return []
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = k.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                if entry.szExeFile.lower() == target:
                    pids.append(int(entry.th32ProcessID))
                ok = k.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k.CloseHandle(snap)
    except Exception:  # noqa: BLE001 - a failed probe means "not found"
        log.exception("Process lookup for %s failed", exe_name)
        return []
    return pids


def is_process_running(exe_name: str) -> bool:
    """True when at least one process named ``exe_name`` runs."""
    return bool(find_process_ids(exe_name))


def _as_hwnd(hwnd: int) -> int:
    # Handles from COM (e.g. ISldWorks.Frame().GetHWnd) are 32-bit and may arrive sign-extended.
    return hwnd & 0xFFFFFFFFFFFFFFFF if hwnd < 0 else hwnd


def top_level_windows(pids: Iterable[int]) -> list[int]:
    """Visible, unowned, titled top-level windows belonging to any of ``pids`` (Z order).

    Never raises: ``None``, a non-iterable or non-integer pids give ``[]``.
    """
    try:
        wanted = {int(p) for p in pids}
    except (TypeError, ValueError):
        return []
    if not IS_WINDOWS or not wanted:
        return []
    found: list[int] = []
    try:
        u = _user32()

        def _callback(hwnd, _lparam):
            pid = wintypes.DWORD(0)
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if (
                pid.value in wanted
                and u.IsWindowVisible(hwnd)
                and not u.GetWindow(hwnd, _GW_OWNER)
                and u.GetWindowTextLengthW(hwnd) > 0
            ):
                found.append(int(hwnd))
            return True

        u.EnumWindows(_WNDENUMPROC(_callback), 0)
    except Exception:  # noqa: BLE001
        log.exception("Window enumeration failed")
        return []
    return found


def bring_window_to_front(hwnd: int) -> bool:
    """Restore ``hwnd`` if minimised and make it the foreground window.

    A maximised window stays maximised (``SW_RESTORE`` is only used when the
    window is iconic). If Windows' foreground lock refuses the first
    ``SetForegroundWindow``, ``AllowSetForegroundWindow(ASFW_ANY)`` is called
    and the request retried once. Returns True when Windows accepted it.
    Never raises: a non-integer or zero ``hwnd`` gives False.
    """
    if not IS_WINDOWS or not isinstance(hwnd, int) or isinstance(hwnd, bool) or not hwnd:
        return False
    try:
        u = _user32()
        handle = _as_hwnd(int(hwnd))
        if not u.IsWindow(handle):
            return False
        u.ShowWindow(handle, _SW_RESTORE if u.IsIconic(handle) else _SW_SHOW)
        if u.SetForegroundWindow(handle):
            return True
        u.AllowSetForegroundWindow(_ASFW_ANY)
        return bool(u.SetForegroundWindow(handle))
    except Exception:  # noqa: BLE001
        log.exception("Could not bring window %s to the front", hwnd)
        return False


def activate_process_window(pids: Iterable[int]) -> bool:
    """Bring the first main window of any of ``pids`` to the front. False when none was found."""
    windows = top_level_windows(pids)
    return bring_window_to_front(windows[0]) if windows else False


def allow_set_foreground_window() -> bool:
    """``AllowSetForegroundWindow(ASFW_ANY)``: let another process bring its window to the front.

    Called before sending ``open`` / ``focus`` to the add-in (Phase 9 link). Never raises; False on
    failure or on a non-Windows system.
    """
    if not IS_WINDOWS:
        return False
    try:
        return bool(_user32().AllowSetForegroundWindow(_ASFW_ANY))
    except Exception:  # noqa: BLE001
        log.exception("AllowSetForegroundWindow failed")
        return False
