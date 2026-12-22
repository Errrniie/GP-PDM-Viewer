r"""Application settings stored as JSON.

Location: ``%APPDATA%\PDMViewer\settings.json``; override with the
``PDM_VIEWER_CONFIG`` environment variable (full path to the JSON file).
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import MISSING, asdict, dataclass, field, fields
from pathlib import Path

APP_DIR_NAME = "PDMViewer"
CONFIG_ENV_VAR = "PDM_VIEWER_CONFIG"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPOSITORY_ROOT = PROJECT_ROOT / "tests" / "fixtures"
"""Development default (a source checkout). Frozen builds use :func:`default_repository_root`."""
MAX_RECENT_ROOTS = 8
VIEWPORT_BACKENDS: tuple[str, ...] = ("gl", "native")
"""Allowed ``Settings.viewport_backend`` values; anything else reads back as ``"gl"``."""
DEFAULT_VIEWPORT_BACKEND = "gl"
REPOSITORY_SOURCES: tuple[str, ...] = ("folder", "server")
"""Allowed ``Settings.repository_source`` values; anything else reads back as ``"folder"``."""
DEFAULT_REPOSITORY_SOURCE = "folder"
DEFAULT_SERVER_URL = "http://127.0.0.1:8000"


def is_frozen() -> bool:
    """True inside a PyInstaller build."""
    return bool(getattr(sys, "frozen", False))


def default_repository_root() -> Path:
    r"""Default repository folder.

    Source checkout: ``<project>\tests\fixtures``. Frozen exe: ``%USERPROFILE%\Documents``
    (or the user's home folder when Documents does not exist), because the
    fixtures folder is not shipped with the exe.
    """
    if not is_frozen():
        return DEFAULT_REPOSITORY_ROOT
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    documents = home / "Documents"
    return documents if documents.is_dir() else home


def _program_files_dirs() -> list[Path]:
    dirs: list[Path] = []
    for var in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        value = os.environ.get(var)
        if value and Path(value) not in dirs:
            dirs.append(Path(value))
    if not dirs:
        dirs.append(Path(r"C:\Program Files"))
    return dirs


def _find_exe(subdir_patterns: list[str], exe_name: str) -> str:
    """Glob ``<Program Files>/<pattern>/**/<exe_name>``; return first hit or ""."""
    for base in _program_files_dirs():
        for pattern in subdir_patterns:
            for parent in sorted(base.glob(pattern)):
                if not parent.is_dir():
                    continue
                direct = parent / exe_name
                if direct.is_file():
                    return str(direct)
                # One level down (e.g. SOLIDWORKS Corp\SOLIDWORKS\SLDWORKS.exe) before the
                # full recursive walk, which takes seconds on a large install tree.
                for hit in sorted(parent.glob(f"*/{exe_name}")):
                    if hit.is_file():
                        return str(hit)
                for hit in sorted(parent.rglob(exe_name)):
                    if hit.is_file():
                        return str(hit)
    return ""


def detect_solidworks() -> str:
    """Return the path to SLDWORKS.exe under Program Files, or ""."""
    return _find_exe(["SOLIDWORKS Corp*", "SolidWorks*", "Dassault Systemes*"], "SLDWORKS.exe")


def detect_bambu_studio() -> str:
    """Return the path to bambu-studio.exe under Program Files, or ""."""
    return _find_exe(["Bambu Studio*", "BambuStudio*"], "bambu-studio.exe")


def _default_cache_dir() -> str:
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return str(Path(local) / APP_DIR_NAME / "cache")


def default_cache_dir() -> str:
    """Default cache folder (``%LOCALAPPDATA%\\PDMViewer\\cache``)."""
    return _default_cache_dir()


@dataclass
class Settings:
    repository_root: str = field(default_factory=lambda: str(default_repository_root()))
    solidworks_exe: str = field(default_factory=detect_solidworks)
    bambu_studio_exe: str = field(default_factory=detect_bambu_studio)
    cache_dir: str = field(default_factory=_default_cache_dir)
    theme: str = "dark"
    recent_repository_roots: list[str] = field(default_factory=list)
    """Most recent first, at most ``MAX_RECENT_ROOTS``; see :func:`add_recent_root`."""
    reuse_running_solidworks: bool = True
    """Edit hands the file to a running SolidWorks (COM) instead of starting a new one."""
    check_updates: bool = True
    """Look for a new version at start (packaged app only); Help > Check for Updates at Start."""
    bambu_hint_dismissed: bool = False
    """The user ticked "Don't show again" on the Bambu Studio single-instance hint."""
    viewport_backend: str = DEFAULT_VIEWPORT_BACKEND
    """3D viewport renderer: ``"gl"`` (GPU-composited QOpenGLWidget) or ``"native"`` (native window
    fallback). Read once at start-up, so a change takes effect after a restart."""

    repository_source: str = DEFAULT_REPOSITORY_SOURCE
    """Where files come from: ``"folder"`` (``repository_root``) or ``"server"`` (the vault API)."""
    server_url: str = DEFAULT_SERVER_URL
    """Base URL of the vault server (used when ``repository_source`` is ``"server"``)."""
    use_proposed_endpoints: bool = False
    """Use the proposed (not yet agreed) v2 API routes, with the v1 fallback."""

    show_planes: bool = True
    """Hide/Show Items: Front/Top/Right reference planes."""
    show_origin: bool = False
    """Hide/Show Items: small axis triad at the model origin."""
    show_triad: bool = True
    """Hide/Show Items: the axis triad in the lower-left corner of the 3D view."""
    show_view_cube: bool = False
    """Hide/Show Items: the small view cube in the upper-right corner."""

    def __post_init__(self) -> None:
        self.viewport_backend = normalize_viewport_backend(self.viewport_backend)
        self.repository_source = normalize_repository_source(self.repository_source)


def normalize_viewport_backend(value: object) -> str:
    """``"GL "`` -> ``"gl"``; anything not in :data:`VIEWPORT_BACKENDS` -> ``"gl"``."""
    text = value.strip().lower() if isinstance(value, str) else ""
    return text if text in VIEWPORT_BACKENDS else DEFAULT_VIEWPORT_BACKEND


def normalize_repository_source(value: object) -> str:
    """``"Server "`` -> ``"server"``; anything not in :data:`REPOSITORY_SOURCES` -> ``"folder"``."""
    text = value.strip().lower() if isinstance(value, str) else ""
    return text if text in REPOSITORY_SOURCES else DEFAULT_REPOSITORY_SOURCE


def validate_server_url(url: object) -> str:
    """"" when ``url`` is a usable ``http(s)://host[:port][/path]`` base URL, else the reason it is not."""
    from urllib.parse import urlsplit

    text = url.strip() if isinstance(url, str) else ""
    if not text:
        return "Enter the server URL, e.g. http://127.0.0.1:8000"
    try:
        parts = urlsplit(text)
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        return "The server URL is not valid."
    if parts.scheme not in ("http", "https"):
        return "The server URL must start with http:// or https://"
    if not parts.hostname:
        return "The server URL has no host name."
    return ""


_TRUE_STRINGS = frozenset({"1", "true", "yes", "on"})
_FALSE_STRINGS = frozenset({"0", "false", "no", "off", ""})
_SKIP = object()


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def add_recent_root(settings: Settings, root: str | Path) -> list[str]:
    """Put ``root`` first in ``settings.recent_repository_roots`` (de-duplicated, max 8).

    Mutates ``settings`` and returns the new list.
    """
    text = str(root)
    roots = [r for r in settings.recent_repository_roots if not _same_path(r, text)]
    roots.insert(0, text)
    settings.recent_repository_roots = roots[:MAX_RECENT_ROOTS]
    return settings.recent_repository_roots


def settings_path() -> Path:
    """Path of the settings JSON file (honours ``PDM_VIEWER_CONFIG``)."""
    override = os.environ.get(CONFIG_ENV_VAR)
    if override:
        return Path(override)
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / APP_DIR_NAME / "settings.json"


def _coerce_bool(value: object) -> object:
    """JSON value -> bool; ``_SKIP`` (use the default) when it is not recognisably boolean."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value != 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE_STRINGS:
            return True
        if text in _FALSE_STRINGS:
            return False
    return _SKIP


_BOOL_FIELDS = frozenset(f.name for f in fields(Settings) if f.default is not MISSING and isinstance(f.default, bool))


def _coerce(name: str, value: object) -> object:
    if name == "recent_repository_roots":
        if not isinstance(value, list):
            return []
        return [str(v) for v in value if isinstance(v, str) and v][:MAX_RECENT_ROOTS]
    if name in _BOOL_FIELDS:
        return _coerce_bool(value)
    if name == "viewport_backend":
        return normalize_viewport_backend(value)
    if name == "repository_source":
        return normalize_repository_source(value)
    return str(value)


def load_settings() -> Settings:
    """Load settings; missing file or keys fall back to defaults. Unknown keys are ignored."""
    path = settings_path()
    data: dict = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}
    known = {f.name for f in fields(Settings)}
    values = {k: _coerce(k, v) for k, v in data.items() if k in known}
    return Settings(**{k: v for k, v in values.items() if v is not _SKIP})


def save_settings(settings: Settings) -> Path:
    """Write settings as JSON; returns the path written."""
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
    return path
