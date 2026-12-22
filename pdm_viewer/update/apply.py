"""Put a downloaded version in place: ``PDMViewer.exe --apply-update <app folder>``.

Runs from the downloaded copy, after the old app has closed. Every replaced file is kept as
``*.pdm-old`` until all of them are in, so a failure puts the old version back. No Qt imports.

SolidWorks holds the add-in's files while it runs, so a change to them waits for it to close; it is
never closed from here. The session agent is asked to exit when its files change, and started again.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from pdm_viewer.update import ADDIN_DIR, AGENT_DIR, AGENT_EXE, APP_EXE, FILE_LIST, MARKER

log = logging.getLogger(__name__)

OLD_SUFFIX = ".pdm-old"
NEW_SUFFIX = ".pdm-new"
CLOSE_WAIT_S = 120
AGENT_WAIT_S = 45
"""The agent refuses to exit in the middle of a Tailscale command, so it is asked again for a while."""
RETRY_S = 15
"""How long a file held by another program (antivirus, for example) is retried."""


def process_is_alive(pid: int) -> bool:
    if sys.platform != "win32" or pid <= 0:
        return False
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        return bool(k.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        k.CloseHandle(handle)


def viewer_processes(app: Path) -> list[int]:
    """Processes that run from the app folder, without the session agent and this process.

    This process counts as inside when the app was extracted to %LOCALAPPDATA%, where downloads go too.
    """
    skip = {os.getpid(), *processes_under(app / AGENT_DIR)}
    return [pid for pid in processes_under(app) if pid not in skip]


def processes_under(folder: Path) -> list[int]:
    """Process ids whose program file is inside ``folder`` ([] on failure or non-Windows)."""
    if sys.platform != "win32":
        return []
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    ]
    k.K32EnumProcesses.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    pids = (wintypes.DWORD * 16384)()
    used = wintypes.DWORD()
    if not k.K32EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(used)):
        return []
    root = os.path.normcase(str(folder.resolve())) + os.sep
    found = []
    for pid in pids[: used.value // ctypes.sizeof(wintypes.DWORD)]:
        handle = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            continue
        try:
            name = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(name))
            if k.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)):
                if os.path.normcase(name.value).startswith(root):
                    found.append(pid)
        finally:
            k.CloseHandle(handle)
    return found


def _retry(action) -> None:
    deadline = time.monotonic() + RETRY_S
    while True:
        try:
            action()
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)


def _listed_files(app: Path) -> set[str]:
    """The files the version in ``app`` shipped, from its own list ({} when it has none)."""
    from pdm_viewer.update.client import is_safe_path

    try:
        names = json.loads((app / FILE_LIST).read_text(encoding="utf-8"))
        return {n for n in names if isinstance(n, str) and is_safe_path(n)}
    except (OSError, ValueError, TypeError):
        return set()


def _same(a: Path, b: Path) -> bool:
    from pdm_viewer.update.client import sha256_of

    return a.is_file() and b.is_file() and a.stat().st_size == b.stat().st_size and sha256_of(a) == sha256_of(b)


def plan(stage: Path, target: Path) -> tuple[list[str], list[str]]:
    """What turns ``target`` into ``stage``: (files to copy in, files to remove)."""
    new = {p.relative_to(stage).as_posix() for p in stage.rglob("*") if p.is_file()}
    keep = {n.lower() for n in new}
    replace = sorted(n for n in new if not _same(stage / n, target / n))
    remove = sorted(n for n in _listed_files(target) if n.lower() not in keep and (target / n).is_file())
    return replace, remove


def in_use(path: Path) -> bool:
    """True when a program has ``path`` loaded (Windows then refuses to open it for writing)."""
    try:
        with path.open("r+b"):
            return False
    except FileNotFoundError:
        return False
    except PermissionError:
        return True


def addin_files_in_use(stage: Path, target: Path) -> bool:
    """True when the update changes the add-in and SolidWorks still has the old one loaded."""
    replace, remove = plan(stage, target)
    changes = any(n.startswith(ADDIN_DIR + "/") for n in [*replace, *remove])
    # Any loaded add-in file means the add-in is running, also when that one file stays the same.
    return changes and any(in_use(p) for p in (target / ADDIN_DIR).glob("*.dll"))


def _agent_request(kind: str) -> dict:
    """One request on the agent's pipe (docs/PHASE10.md). Plain file calls: no Qt in the updater."""
    from pdm_viewer.link import protocol

    with open("\\\\.\\pipe\\" + protocol.agent_pipe_name(), "r+b", buffering=0) as pipe:
        pipe.write(protocol.encode_line(protocol.make_request(kind)))
        line = b""
        while not line.endswith(b"\n"):
            data = pipe.read(4096)
            if not data:
                break
            line += data
    return protocol.decode_reply(line.strip())


def stop_agent(target: Path) -> bool:
    """Ask the agent that runs from ``target`` to exit; True when it was running. Raises when it stays."""
    folder = target / AGENT_DIR
    if not processes_under(folder):
        return False
    deadline = time.monotonic() + AGENT_WAIT_S
    asked = False
    while processes_under(folder):
        if time.monotonic() >= deadline:
            raise TimeoutError("The Goose PDM agent did not close. Right-click its tray icon and choose Exit")
        if not asked:
            try:
                reply = _agent_request("quit")
                asked = bool(reply.get("ok"))
                if not asked:
                    log.info("The agent answered: %s", reply.get("error"))
            except (OSError, ValueError) as exc:  # starting up or just gone
                log.info("Agent pipe: %s", exc)
        time.sleep(0.3)
    return True


def _start(exe: Path, *args: str) -> None:
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    subprocess.Popen([str(exe), *args], cwd=str(Path.home()), env=env)


def apply_files(stage: Path, target: Path) -> int:
    """Make ``target`` hold the version in ``stage``; returns the number of files changed.

    Files that no version shipped (the user's own) are left alone. On any error the old files
    are put back and the error is raised again.
    """
    replace, remove = plan(stage, target)
    incoming_names = set(replace)

    backups: list[tuple[Path, Path]] = []  # (original, backup)
    added: list[Path] = []
    try:
        for name in replace:  # copy first: the slow part, and the one that can run out of disk
            incoming = target / (name + NEW_SUFFIX)
            incoming.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(stage / name, incoming)
        for name in [*replace, *remove]:
            path = target / name
            if path.exists():
                backup = target / (name + OLD_SUFFIX)
                _retry(lambda path=path, backup=backup: os.replace(path, backup))
                backups.append((path, backup))
            if name in incoming_names:
                _retry(lambda path=path: os.replace(str(path) + NEW_SUFFIX, path))
                added.append(path)
    except BaseException:
        for path in added:
            _quietly(path.unlink)
        for path, backup in reversed(backups):
            _quietly(lambda path=path, backup=backup: _retry(lambda: os.replace(backup, path)))
        for name in replace:
            _quietly((target / (name + NEW_SUFFIX)).unlink)
        raise
    for _path, backup in backups:
        _quietly(backup.unlink)
    return len(replace) + len(remove)


def _quietly(action) -> None:
    try:
        action()
    except OSError as exc:
        log.warning("%s", exc)


def _tell(text: str, icon: int = 0x30) -> None:
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, text, "PDM Viewer update", icon | 0x10000)


def _wait(busy, seconds: float, problem: str) -> None:
    deadline = time.monotonic() + seconds
    while busy():
        if time.monotonic() >= deadline:
            raise TimeoutError(problem)
        time.sleep(0.3)


def _install(stage: Path, target: Path) -> None:
    """Wait, stop the agent when needed, swap. The agent is started again whatever happens."""
    marker = target / MARKER
    marker.write_text(str(os.getpid()), encoding="ascii")
    agent_was_running = bool(processes_under(target / AGENT_DIR))
    try:
        _wait(lambda: viewer_processes(target), CLOSE_WAIT_S, "PDM Viewer is still open. Close every PDM Viewer window")
        # The app already waited for this before it closed; here it covers a SolidWorks started since.
        _wait(lambda: addin_files_in_use(stage, target), CLOSE_WAIT_S, "SolidWorks is still open. Save your work and close it")
        replace, remove = plan(stage, target)
        if any(n.startswith(AGENT_DIR + "/") for n in [*replace, *remove]):
            stop_agent(target)
        log.info("Updated %s: %d files", target, apply_files(stage, target))
    finally:
        _quietly(marker.unlink)
        if agent_was_running and not processes_under(target / AGENT_DIR) and (target / AGENT_EXE).is_file():
            _quietly(lambda: _start(target / AGENT_EXE, "--started-by", "update"))


def main(argv: list[str]) -> int:
    """``argv``: ``<app folder> [--no-viewer] [--no-start]``.

    ``--no-viewer``: say that the update is in instead of opening the viewer (it was not open before).
    ``--no-start``: no message box and no viewer (tests).
    """
    target = Path(argv[0]).resolve()
    stage = Path(sys.executable).resolve().parent
    logging.basicConfig(
        filename=str(stage.parent / "update.log"), level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    problem = ""
    try:
        if not (target / APP_EXE).is_file() or target == stage:
            raise ValueError(f"not an app folder: {target}")
        _install(stage, target)
    except Exception as exc:  # noqa: BLE001 - reported to the user
        log.exception("Update failed")
        problem = f"The update was not installed; your current version is unchanged.\n\n{exc}, then try again."
    if "--no-start" not in argv[1:]:
        if problem:
            _tell(problem)
        elif "--no-viewer" in argv[1:]:
            _tell("PDM Viewer is up to date.", 0x40)
        if "--no-viewer" not in argv[1:] and (target / APP_EXE).is_file() and not viewer_processes(target):
            _start(target / APP_EXE)
    return 1 if problem else 0
