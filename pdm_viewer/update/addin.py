r"""One-time setup of the shipped SolidWorks add-in, and its removal (docs/UPDATES.md). No Qt imports.

Windows must be told once where ``addin\GoosePdm.dll`` is (RegAsm, needs an administrator). Updates
replace the DLL in place and keep its assembly version, so that registration stays valid.
Everything per user is written by this process and not by the elevated one, which may run as another user.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import sys
from collections.abc import Callable
from pathlib import Path
from urllib.parse import unquote, urlsplit

from pdm_viewer import win32_util
from pdm_viewer.update import ADDIN_DLL, AGENT_DIR, AGENT_EXE, APP_EXE
from pdm_viewer.update.apply import processes_under, stop_agent

log = logging.getLogger(__name__)

CLSID = "{3553B005-AC89-4E5D-9554-38692EAA1DC1}"  # SwAddin's [Guid]
CLASS_KEY = rf"SOFTWARE\Classes\CLSID\{CLSID}\InprocServer32"
STARTUP_KEY = rf"Software\SolidWorks\AddInsStartup\{CLSID}"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "GoosePdmAgent"
REGASM_WAIT_MS = 120_000
_ERROR_CANCELLED = 1223


class AddinSetupError(Exception):
    """Setup or removal did not happen; the text is shown to the user."""


Confirm = Callable[[str], bool]


def is_shipped(app: Path) -> bool:
    return (app / ADDIN_DLL).is_file()


def set_up(app: Path, confirm: Confirm) -> str:
    """Register the add-in and point its settings at this folder. Returns the result text ("" when declined)."""
    dll = app / ADDIN_DLL
    if not dll.is_file():
        raise AddinSetupError("This copy of PDM Viewer has no SolidWorks add-in.")
    _need_solidworks_closed()
    current = registered_dll()
    if current is not None and not _same(current, dll):
        if not confirm(
            f"SolidWorks now uses the Goose PDM add-in from another folder:\n{current}\n\n"
            f"Use the one in this folder instead?\n{dll}"
        ):
            return ""
    elif not confirm(
        "This adds Goose PDM to SolidWorks for this PC. Windows asks for an administrator once.\n\n"
        "Keep the PDMViewer folder where it is afterwards. If you move it, run this again.\n\nContinue?"
    ):
        return ""
    settings_file = settings_path()
    settings = _read_settings(settings_file)  # before anything is changed: an unreadable file stops here
    unblock(app)
    _regasm("/codebase", dll)
    if not _same(registered_dll(), dll):
        raise AddinSetupError("Windows did not register the add-in. Nothing else was changed.")
    _set_current_user(STARTUP_KEY, None, 1)
    settings["ViewerExePath"] = str(app / APP_EXE)
    if (app / AGENT_EXE).is_file():
        settings["AgentExePath"] = str(app / AGENT_EXE)
    _write_settings(settings_file, settings)
    note = _make_folders(settings)
    return (
        "The Goose PDM add-in is set up. Start SolidWorks; the Goose PDM panel is on the right.\n\n"
        "A new setup starts in practice mode (Offline mock): nothing reaches a server. To use the team's vault, "
        "open the panel's Settings, choose Live server and type the address your team gave you." + note
    )


def remove(app: Path, confirm: Confirm) -> str:
    """Undo :func:`set_up`. Parts, settings and the viewer stay."""
    dll = app / ADDIN_DLL
    current = registered_dll()
    if current is None or not _same(current, dll):
        where = f" It is registered from:\n{current}" if current else ""
        raise AddinSetupError(f"The add-in in this folder is not set up in SolidWorks.{where}")
    _need_solidworks_closed()
    if not confirm("This removes Goose PDM from SolidWorks. Your parts and settings stay.\n\nContinue?"):
        return ""
    _regasm("/unregister", dll)
    if registered_dll() is not None:
        raise AddinSetupError("Windows did not remove the add-in.")
    _delete_current_user(STARTUP_KEY)
    command = _read_run_entry()
    if command and str(app / AGENT_EXE).lower() in command.lower():
        _delete_run_entry()
    if processes_under(app / AGENT_DIR):
        try:
            stop_agent(app)
        except TimeoutError as exc:
            log.warning("%s", exc)
    return "Goose PDM is removed from SolidWorks."


# ------------------------------------------------------------------- settings
def settings_path() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "GoosePdm" / "settings.json"


def _read_settings(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}  # the add-in fills in its own defaults
    except (OSError, ValueError) as exc:
        raise AddinSetupError(f"The Goose PDM settings could not be read: {path}\n{exc}") from exc
    if not isinstance(data, dict):
        raise AddinSetupError(f"The Goose PDM settings could not be read: {path}")
    return data


def _write_settings(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        new = path.with_suffix(".json.new")
        new.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(new, path)
    except OSError as exc:
        raise AddinSetupError(f"The add-in is registered, but its settings could not be written: {exc}") from exc


def _make_folders(settings: dict) -> str:
    """The add-in needs its workspace and STEP folders and does not create them. Returns a note on failure."""
    folders = [
        settings.get("WorkspacePath") or r"C:\GoosePDM\Workspace",
        settings.get("StepOutputPath") or r"C:\GoosePDM\STEP",
    ]
    try:
        for folder in folders:
            Path(folder).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return f"\n\nCreate this folder yourself, or choose another in Settings: {exc.filename}"
    return ""


# -------------------------------------------------------------------- Windows
def _need_solidworks_closed() -> None:
    if win32_util.is_process_running("SLDWORKS.exe"):
        raise AddinSetupError("Save your work and close SolidWorks first, then try again.")


def unblock(app: Path) -> None:
    """Remove the "came from the internet" mark of a downloaded zip; .NET refuses to load marked files."""
    for path in app.rglob("*"):
        if path.suffix.lower() in (".dll", ".exe", ".pyd"):
            try:
                os.remove(f"{path}:Zone.Identifier")
            except OSError:
                pass  # not marked


def _same(a: Path | None, b: Path) -> bool:
    return a is not None and os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def codebase_to_path(url: str) -> Path:
    """RegAsm's ``file:///C:/a%20b/x.DLL`` -> path."""
    parts = urlsplit(url.replace("#", "%23"))
    return Path(unquote(parts.path).lstrip("/"))


def registered_dll() -> Path | None:
    """The DLL SolidWorks loads for the add-in now, or None."""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, CLASS_KEY, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            return codebase_to_path(winreg.QueryValueEx(key, "CodeBase")[0])
    except OSError:
        return None


def _set_current_user(key_name: str, value_name: str | None, number: int) -> None:
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_name) as key:
        winreg.SetValueEx(key, value_name, 0, winreg.REG_DWORD, number)


def _delete_current_user(key_name: str) -> None:
    import winreg

    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_name)
    except FileNotFoundError:
        pass


def _read_run_entry() -> str:
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return str(winreg.QueryValueEx(key, RUN_VALUE)[0])
    except OSError:
        return ""


def _delete_run_entry() -> None:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        winreg.DeleteValue(key, RUN_VALUE)


def _regasm(option: str, dll: Path) -> None:
    """Run the 64-bit RegAsm as administrator (one Windows prompt) and wait for it."""
    regasm = Path(os.environ.get("SystemRoot", r"C:\Windows")) / r"Microsoft.NET\Framework64\v4.0.30319\RegAsm.exe"
    if not regasm.is_file():
        raise AddinSetupError("The 64-bit .NET Framework 4.8 is missing on this PC.")
    code = _run_elevated(regasm, f'{option} "{dll}"')
    if code != 0:
        raise AddinSetupError(f"Windows could not change the add-in's registration (RegAsm code {code}).")


def _run_elevated(program: Path, arguments: str) -> int:
    from ctypes import wintypes

    class Info(ctypes.Structure):  # SHELLEXECUTEINFOW
        _fields_ = [
            ("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE),
        ]

    if sys.platform != "win32":
        raise AddinSetupError("Only on Windows.")
    info = Info(cbSize=ctypes.sizeof(Info), fMask=0x40, lpVerb="runas", lpFile=str(program), lpParameters=arguments)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        error = ctypes.get_last_error()
        if error == _ERROR_CANCELLED:
            raise AddinSetupError("The administrator prompt was declined. Nothing was changed.")
        raise AddinSetupError(f"Windows could not start {program.name} (error {error}).")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    try:
        if kernel32.WaitForSingleObject(info.hProcess, REGASM_WAIT_MS) != 0:
            raise AddinSetupError(f"{program.name} did not finish.")
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        return code.value
    finally:
        kernel32.CloseHandle(info.hProcess)
