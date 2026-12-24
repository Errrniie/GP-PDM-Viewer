"""Find, download and start an update. No Qt imports.

A release is two files: ``manifest.json`` (every file of the app with its SHA-256 and its position in
the zip) and the full app zip. The zip is also the first-time download. An update hashes the installed
files and fetches only the parts of the zip that differ, with HTTP range requests.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin, urlsplit

import pdm_viewer
from pdm_viewer.config import APP_DIR_NAME, is_frozen
from pdm_viewer.net import HTTPSHandler
from pdm_viewer.update import APP_EXE, MANIFEST_FORMAT, MANIFEST_NAME
from pdm_viewer.update.apply import addin_files_in_use, processes_under, viewer_processes

log = logging.getLogger(__name__)

URL_ENV_VAR = "PDM_VIEWER_UPDATE_URL"
"""Full manifest URL that replaces the GitHub one (testing)."""
TIMEOUT_S = 20
CHUNK = 256 * 1024
MERGE_GAP = 256 * 1024
"""Changed files this close together in the zip are fetched with one request."""
MAX_MANIFEST_BYTES = 5 * 1024 * 1024
FREE_SPACE_MARGIN = 100 * 1024 * 1024
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


class UpdateError(Exception):
    """The update cannot go on; the text is shown to the user."""


class UpdateCancelled(Exception):
    """The user pressed Cancel."""


@dataclass(frozen=True)
class RemoteFile:
    path: str  # relative to the app folder, with "/"
    size: int
    sha256: str
    offset: int  # of the compressed data in the zip
    packed: int  # compressed size
    deflated: bool


@dataclass(frozen=True)
class Update:
    version: str
    notes: str
    package_url: str
    files: tuple[RemoteFile, ...]


def parse_version(text: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", text)
    if not match:
        raise ValueError(f"Not a version (expected 1.2.3): {text!r}")
    return tuple(int(n) for n in match.groups())  # type: ignore[return-value]


def app_dir() -> Path:
    """Folder of the running packaged app."""
    return Path(sys.executable).resolve().parent


def updates_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local) / APP_DIR_NAME / "updates"


def manifest_url() -> str:
    """Where to look for the newest version; "" when no release place is set up."""
    override = os.environ.get(URL_ENV_VAR, "").strip()
    if override:
        return override
    repo = pdm_viewer.UPDATE_REPO
    return f"https://github.com/{repo}/releases/latest/download/{MANIFEST_NAME}" if repo else ""


def unavailable_reason() -> str:
    """"" when this copy can update itself, else why not."""
    if not is_frozen():
        return "This copy runs from source code. Only the packaged app (PDMViewer.exe) updates itself."
    if not manifest_url():
        return "This build has no update location set."
    return ""


# ------------------------------------------------------------------- manifest
def _check_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in _LOCAL_HOSTS):
        raise UpdateError("The update address is not secure (https).")
    return url


class _SafeRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, headers: dict[str, str] | None = None):
    request = urllib.request.Request(_check_url(url), headers={"User-Agent": "PDMViewer", **(headers or {})})
    return urllib.request.build_opener(_SafeRedirects, HTTPSHandler()).open(request, timeout=TIMEOUT_S)


def is_safe_path(path: str) -> bool:
    """True for a plain relative path that stays inside the app folder."""
    parts = path.split("/")
    return (
        bool(path)
        and not any(c in path for c in '\\:*?"<>|')
        and not any(ord(c) < 32 for c in path)
        and all(p and p.strip(". ") and not p.endswith((".", " ")) for p in parts)
        and not PurePosixPath(path).is_absolute()
    )


def parse_manifest(data: bytes, url: str) -> Update:
    """Validate a downloaded manifest. Raises :class:`UpdateError`."""
    try:
        raw = json.loads(data)
        if raw["format"] != MANIFEST_FORMAT:
            raise UpdateError("This update needs a newer app. Download the full app again.")
        parse_version(raw["version"])
        files = tuple(
            RemoteFile(str(f["path"]), int(f["size"]), str(f["sha256"]), int(f["offset"]), int(f["packed"]),
                       bool(f["deflated"]))
            for f in raw["files"]
        )
        package_url = urljoin(url, str(raw["package"]))
        notes = str(raw.get("notes", ""))
    except (ValueError, KeyError, TypeError) as exc:
        raise UpdateError("The update information is damaged.") from exc
    names = {f.path.lower() for f in files}
    if len(names) != len(files) or APP_EXE.lower() not in names or not all(is_safe_path(f.path) for f in files):
        raise UpdateError("The update information is damaged.")
    if any(min(f.size, f.offset, f.packed) < 0 for f in files):
        raise UpdateError("The update information is damaged.")
    return Update(raw["version"], notes, _check_url(package_url), files)


def check(current: str | None = None) -> Update | None:
    """The newest release when it is newer than ``current`` (default: this app), else None."""
    url = manifest_url()
    try:
        with _open(url) as response:
            data = response.read(MAX_MANIFEST_BYTES + 1)
    except (OSError, http.client.HTTPException) as exc:  # URLError, HTTPError, timeouts
        raise UpdateError(f"Could not check for updates: {exc}") from exc
    update = parse_manifest(data, url)
    newer = parse_version(update.version) > parse_version(current or pdm_viewer.__version__)
    return update if newer else None


# ------------------------------------------------------------------- download
def sha256_of(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def changed_files(update: Update, installed: Path) -> list[RemoteFile]:
    """The files of ``update`` that are missing from ``installed`` or differ there."""
    result = []
    for f in update.files:
        local = installed / f.path
        try:
            same = local.is_file() and local.stat().st_size == f.size and sha256_of(local) == f.sha256
        except OSError:
            same = False
        if not same:
            result.append(f)
    return result


def _groups(files: list[RemoteFile]) -> list[list[RemoteFile]]:
    groups: list[list[RemoteFile]] = []
    for f in sorted(files, key=lambda f: f.offset):
        if groups and f.offset - (groups[-1][-1].offset + groups[-1][-1].packed) <= MERGE_GAP:
            groups[-1].append(f)
        else:
            groups.append([f])
    return groups


def _write_file(f: RemoteFile, target: Path, chunks) -> None:
    """Unpack ``chunks`` to ``target``, checking size and SHA-256."""
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    written = 0
    unpack = zlib.decompressobj(-zlib.MAX_WBITS) if f.deflated else None
    try:
        with target.open("wb") as out:
            for chunk in chunks:
                data = unpack.decompress(chunk) if unpack else chunk
                written += len(data)
                if written > f.size:
                    raise UpdateError(f"The download of {f.path} is damaged. Try again.")
                digest.update(data)
                out.write(data)
            if unpack:
                tail = unpack.flush()
                written += len(tail)
                digest.update(tail)
                out.write(tail)
    except zlib.error as exc:
        raise UpdateError(f"The download of {f.path} is damaged. Try again.") from exc
    if written != f.size or digest.hexdigest() != f.sha256:
        raise UpdateError(f"The download of {f.path} is damaged. Try again.")


def _fetch(update: Update, files: list[RemoteFile], dest: Path, tick: Callable[[int], None]) -> None:
    for group in _groups(files):
        start = group[0].offset
        end = max(f.offset + f.packed for f in group)
        with _open(update.package_url, {"Range": f"bytes={start}-{end - 1}"}) as response:
            position = start if response.status == 206 else 0  # 200: the server sent the whole zip

            def read(count: int):
                nonlocal position
                while count > 0:
                    data = response.read(min(CHUNK, count))
                    if not data:
                        raise UpdateError("The download stopped early. Try again.")
                    position += len(data)
                    count -= len(data)
                    tick(len(data))
                    yield data

            for f in group:
                for _ in read(f.offset - position):
                    pass
                _write_file(f, dest / f.path, read(f.packed))


def _check_writable(folder: Path) -> None:
    try:
        for place in (folder, folder / "_internal"):
            with tempfile.TemporaryFile(dir=place):
                pass
    except OSError as exc:
        raise UpdateError(
            f"Windows does not allow changes in {folder}. Move the PDMViewer folder somewhere you own, "
            "for example your Documents folder, and try again."
        ) from exc


def prepare(
    update: Update,
    installed: Path,
    progress: Callable[[int, int], None] = lambda done, total: None,
    cancelled: Callable[[], bool] = lambda: False,
) -> Path:
    """Build a complete, verified copy of the new version next to the settings; returns its folder.

    ``installed`` is only read. ``progress(done, total)`` counts downloaded bytes.
    """
    _check_writable(installed)
    stage = updates_dir() / f"{update.version}-{os.getpid()}"
    try:
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(stage).free < sum(f.size for f in update.files) + FREE_SPACE_MARGIN:
            raise UpdateError("There is not enough free disk space for the update.")
        changed = changed_files(update, installed)
        changed_paths = {f.path for f in changed}
        for f in update.files:
            if cancelled():
                raise UpdateCancelled
            if f.path not in changed_paths:
                (stage / f.path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(installed / f.path, stage / f.path)
        total = sum(g[-1].offset + g[-1].packed - g[0].offset for g in _groups(changed))
        done = 0
        progress(0, total)

        def tick(count: int) -> None:
            nonlocal done
            if cancelled():
                raise UpdateCancelled
            done += count
            progress(min(done, total), total)

        _fetch(update, changed, stage, tick)
        return stage
    except (OSError, http.client.HTTPException) as exc:
        shutil.rmtree(stage, ignore_errors=True)
        raise UpdateError(f"The update could not be downloaded: {exc}") from exc
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise


# ---------------------------------------------------------------- hand-over
def other_windows_running(installed: Path) -> bool:
    """True when another viewer runs from the app folder. The session agent does not count: the updater stops it."""
    return any(pid != os.getpid() for pid in viewer_processes(installed))


def solidworks_must_close(stage: Path, installed: Path) -> bool:
    """True while SolidWorks has the add-in loaded and this update changes it."""
    return addin_files_in_use(stage, installed)


def start_apply(stage: Path, installed: Path, open_viewer: bool = True) -> None:
    """Start the new version's updater. The caller must close the app right after."""
    # PyInstaller: start the child as a program of its own, not as a helper of this one.
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    try:
        command = [str(stage / APP_EXE), "--apply-update", str(installed), *([] if open_viewer else ["--no-viewer"])]
        subprocess.Popen(command, cwd=str(stage.parent), env=env)
    except OSError as exc:
        raise UpdateError(f"The update could not be started: {exc}") from exc


def clean_up(installed: Path) -> None:
    """Remove downloaded copies that nothing uses any more."""
    running = {str(pid) for pid in processes_under(installed)}
    try:
        stages = [p for p in updates_dir().iterdir() if p.is_dir()]
    except OSError:
        return
    for stage in stages:
        if stage.name.rpartition("-")[2] not in running and not processes_under(stage):
            shutil.rmtree(stage, ignore_errors=True)
