"""Repository over the PDM vault API (docs/viewer-handoff.md, docs/PHASE8.md).

Read-only: only GET requests, STEP files only, downloaded into the viewer's own
cache and addressed by ``step_sha256``. No Qt imports allowed here, and no
network call may be made on the GUI thread (callers run these in workers).
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Collection, Protocol
from urllib.parse import quote, urlencode

from pdm_viewer.model.entry import FileEntry, VaultInfo
from pdm_viewer.net import HTTPSHandler, connection_problem

log = logging.getLogger(__name__)

# docs/VERSION-NAMING.md (AJ's numbering): the server issues the part key ``<PROJECT>-<CAT>-<SERIAL>``
# (serial of at least 4 digits). The file name is ``<key>_<slug>`` and is the SAME for every version;
# a read-only copy of an older version (``_history``, or a cached STEP) adds ``@v<N>``. Both regexes
# are case-sensitive; the second works on a name WITHOUT extension.
_PROJECT_RE = r"[A-Z0-9]+(?:-[A-Z0-9]+)*"
PART_KEY_RE = rf"^({_PROJECT_RE})-([A-Z0-9]+)-([0-9]{{4,}})$"
PART_FILE_RE = rf"^(({_PROJECT_RE})-([A-Z0-9]+)-[0-9]{{4,}})_([A-Za-z0-9-]+)(?:@v([0-9]+))?$"
_PART_KEY = re.compile(PART_KEY_RE)
_PART_FILE = re.compile(PART_FILE_RE)
_PART_NAME = re.compile(rf"^({_PROJECT_RE})-([A-Z0-9]+)-([0-9]{{4,}})(?:[_ ]+(.+?))?(?:@v([0-9]+))?$")
_SLUG_RUNS = re.compile(r"[^A-Za-z0-9]+")
_SHA_RE = re.compile(r"^[0-9a-f]{8,64}$")

DEFAULT_CATEGORIES: tuple[str, ...] = ("MEC", "ASM", "ELE", "PUR")
"""Category codes used until ``GET /categories`` has answered."""

LIST_TIMEOUT = 5.0
DOWNLOAD_TIMEOUT = 600.0
LIST_CAP = 50  # the server never returns more than this many items from GET /parts
CHUNK = 1 << 16


# ---------------------------------------------------------------- parsing helpers
def is_part_key(text: str) -> bool:
    """True when ``text`` has the form of a part key (``GB4-MEC-0001``). Case-sensitive."""
    return isinstance(text, str) and _PART_KEY.fullmatch(text) is not None


def format_version(version: int) -> str:
    """A version as shown everywhere: 4 digits (``0003``), never ``v3``."""
    return f"{int(version):04d}"


def part_number_from_name(name: str, categories: Collection[str] = DEFAULT_CATEGORIES,
                          ) -> tuple[str, int | None] | None:
    """``(key, version or None)`` from a file / product name, or None when it is not a vault part.

    ``name`` is taken without extension. ``GB4-MEC-0001_Demo-block`` gives the key and no version
    (the name is the same for every version); the ``@v2`` copy of an older version gives 2. A bare
    key is not a file name. The category must be one of ``categories``.
    """
    match = _PART_FILE.fullmatch((name or "").strip())
    if match is None or match.group(3) not in categories:
        return None
    if match.group(5) is None:
        return match.group(1), None
    version = int(match.group(5))
    return (match.group(1), version) if version >= 1 else None


def name_slug_from_file_name(name: str) -> str:
    """``Demo-block`` from ``GB4-MEC-0001_Demo-block@v2``, or "" when it is not a part file name."""
    match = _PART_FILE.fullmatch((name or "").strip())
    return match.group(4) if match is not None else ""


@dataclass(frozen=True)
class PartName:
    """The pieces of a part name: ``GB4-MEC-0001_Demo-block`` -> GB4, MEC, 0001, Demo block."""

    project: str
    category: str
    serial: str
    title: str = ""
    version: int | None = None

    @property
    def key(self) -> str:
        return f"{self.project}-{self.category}-{self.serial}"


def split_part_name(name: str) -> PartName | None:
    """The pieces of a part name for display, or None when it has another form (a bought screw).

    More lenient than :func:`part_number_from_name`: any category, and a bare key is fine too.
    """
    match = _PART_NAME.fullmatch((name or "").strip())
    if match is None:
        return None
    project, category, serial, title, version = match.groups()
    return PartName(project, category, serial, (title or "").replace("-", " ").replace("_", " ").strip(),
                    int(version) if version else None)


def vault_label(key: str, name: str = "", version: int | None = None) -> str:
    """A part as shown in texts: ``GB4-MEC-0001  Demo block  \u00b7 0003`` (key, name, version)."""
    text = f"{key}  {name}" if name else key
    return text if version is None else f"{text}  \u00b7 {format_version(version)}"


def parse_timestamp(text: str) -> datetime:
    """Parse an API timestamp as UTC (aware). The zone suffix is optional."""
    value = (text or "").strip()
    if value.endswith(("Z", "z")):
        value = value[:-1] + "+00:00"
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def slugify(text: str) -> str:
    """File-name slug (handoff section 4): runs outside A-Za-z0-9 become ``-``, max 60."""
    return _SLUG_RUNS.sub("-", text or "").strip("-")[:60].strip("-")


def part_file_stem(key: str, name: str) -> str:
    """``GB4-MEC-0001_Demo-block``: the file name (no extension) of every version of a part."""
    slug = slugify(name)
    return f"{key}_{slug}" if slug else key


def step_file_name(key: str, name: str, version: int) -> str:
    """The cached STEP's file name: ``GB4-MEC-0001_Demo-block@v3.step`` (unique per version)."""
    return f"{part_file_stem(key, name)}@v{int(version)}.step"


# ---------------------------------------------------------------- errors
class VaultError(OSError):
    """Base of every vault failure; ``message`` is text for the user."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status

    def __str__(self) -> str:
        return self.message


class NotConnected(VaultError):
    def __init__(self) -> None:
        super().__init__("Not connected through Tailscale", 401)


class NotRegistered(VaultError):
    def __init__(self, detail: str = "") -> None:
        super().__init__(detail or "Login not registered", 403)


class NotFoundOnServer(VaultError):
    def __init__(self, subject: str) -> None:
        super().__init__(f"Not found on the server: {subject}", 404)
        self.subject = subject


class ServerError(VaultError):
    def __init__(self, status: int = 500) -> None:
        super().__init__(f"Server error {status}", status)


class Unreachable(VaultError):
    """No usable answer; ``reason`` says why and is part of ``message``."""

    SUMMARY = "Server unreachable"

    def __init__(self, reason: str = "", *, timed_out: bool = False) -> None:
        super().__init__(f"{self.SUMMARY}: {reason}" if reason else self.SUMMARY)
        self.reason = reason
        self.timed_out = timed_out


class NoPreview(VaultError):
    """The version has no STEP (or, with ``version=None``, nothing is pushed yet)."""

    def __init__(self, part_number: str, version: int | None = None) -> None:
        if version is None:
            super().__init__(f"{part_number} has no pushed version yet")
        else:
            super().__init__(f"No preview: version {format_version(version)} of {part_number} has no STEP")
        self.part_number = part_number
        self.version = version


class HashMismatch(VaultError):
    def __init__(self, part_number: str, version: int | None) -> None:
        label = f"{part_number} version {format_version(version)}" if version is not None else part_number
        super().__init__(f"Download of {label} failed its hash check")


# ---------------------------------------------------------------- transport
class Transport(Protocol):
    def get_json(self, path: str, params: dict[str, str] | None = None,
                 timeout: float = LIST_TIMEOUT) -> Any: ...

    def download(self, path: str, dest: Path, timeout: float = DOWNLOAD_TIMEOUT) -> str: ...


def _error_detail(body: bytes) -> str:
    """The text of a ``{"detail": ...}`` error body (422 gives a list); "" when not JSON."""
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return ""
    detail = data.get("detail") if isinstance(data, dict) else None
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):
        parts = [str(d.get("msg", d)) if isinstance(d, dict) else str(d) for d in detail]
        return "; ".join(parts)
    return ""


class HttpTransport:
    """GET-only HTTP over urllib; maps statuses and network errors to VaultError."""

    def __init__(self, base_url: str) -> None:
        self._base = base_url.rstrip("/")
        # No system proxy: the server is on the tailnet or on localhost.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), HTTPSHandler())

    @property
    def base_url(self) -> str:
        return self._base

    def _open(self, path: str, params: dict[str, str] | None, timeout: float):
        """One GET, tried a second time when it timed out.

        While the app starts, loading the 3D libraries can stop every other thread for seconds. On a slow PC
        that alone used up the time limit, with a server that had answered at once.
        """
        try:
            return self._open_once(path, params, timeout)
        except Unreachable as exc:
            if not exc.timed_out:
                raise
        log.info("GET %s: trying again", path)
        return self._open_once(path, params, timeout)

    def _open_once(self, path: str, params: dict[str, str] | None, timeout: float):
        url = self._base + path
        if params:
            url += "?" + urlencode(params)
        request = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
        started = time.monotonic()
        try:
            response = self._opener.open(request, timeout=timeout)
            log.info("GET %s -> %s in %.0f ms", path, response.status, (time.monotonic() - started) * 1000)
            return response
        except urllib.error.HTTPError as exc:
            log.info("GET %s -> %d", url, exc.code)
            try:
                body = exc.read()
            except OSError:
                body = b""
            finally:
                exc.close()
            raise self._status_error(exc.code, path, body) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError,
                http.client.HTTPException, OSError) as exc:
            log.warning("GET %s failed after %.0f ms: %r", url, (time.monotonic() - started) * 1000, exc)
            timed_out = isinstance(getattr(exc, "reason", exc), TimeoutError)
            raise Unreachable(connection_problem(exc), timed_out=timed_out) from None

    @staticmethod
    def _status_error(status: int, path: str, body: bytes) -> VaultError:
        if status == 401:
            return NotConnected()
        if status == 403:
            return NotRegistered(_error_detail(body))
        if status == 404:
            return NotFoundOnServer(path)
        log.warning("Server answered %d: %s", status, body[:500].decode("utf-8", "replace"))
        return ServerError(status)

    def get_json(self, path: str, params: dict[str, str] | None = None,
                 timeout: float = LIST_TIMEOUT) -> Any:
        response = self._open(path, params, timeout)
        try:
            raw = response.read()
        except (TimeoutError, ConnectionError, http.client.HTTPException, OSError) as exc:
            raise Unreachable(connection_problem(exc)) from None
        finally:
            response.close()
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            log.warning("Bad JSON from %s: %r", path, raw[:200])
            raise ServerError(getattr(response, "status", 200)) from None

    def download(self, path: str, dest: Path, timeout: float = DOWNLOAD_TIMEOUT) -> str:
        response = self._open(path, None, timeout)
        digest = hashlib.sha256()
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with response, open(dest, "wb") as out:
                while True:
                    chunk = response.read(CHUNK)
                    if not chunk:
                        break
                    digest.update(chunk)
                    out.write(chunk)
        except (TimeoutError, ConnectionError, http.client.HTTPException) as exc:
            log.info("Download %s failed: %r", path, exc)
            raise Unreachable(connection_problem(exc)) from None
        return digest.hexdigest()


# ---------------------------------------------------------------- value types
@dataclass(frozen=True)
class Me:
    login: str
    name: str
    role: str
    is_admin: bool = False


@dataclass(frozen=True)
class VersionInfo:
    id: int
    number: int
    step_sha256: str | None
    comment: str
    author: str
    created_at: str


@dataclass(frozen=True)
class WhereUsed:
    """One where-used row: ``assembly`` (a key) at its latest version uses ``child_version``."""

    assembly: str
    assembly_version: int
    child_version: int
    quantity: int

    def text(self) -> str:
        """``GB4-ASM-0001 (version 0005) uses version 0002, quantity 4``."""
        return (f"{self.assembly} (version {format_version(self.assembly_version)}) "
                f"uses version {format_version(self.child_version)}, quantity {self.quantity}")


@dataclass(frozen=True)
class PartDetails:
    locked_by: str | None
    locked_at: str | None
    latest_version: int | None
    latest_step_sha256: str | None


@dataclass(frozen=True)
class PartList:
    items: list[FileEntry]
    truncated: bool


# ---------------------------------------------------------------- STEP cache
class StepCache:
    """Hash-addressed STEP files: ``root/<sha[:2]>/<sha>/<file name>.step``."""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    @property
    def root(self) -> Path:
        return self._root

    @staticmethod
    def _norm(sha: str) -> str:
        key = (sha or "").lower()
        if not _SHA_RE.match(key):
            raise ValueError(f"Not a valid hash: {sha!r}")
        return key

    def _folder(self, sha: str) -> Path:
        return self._root / sha[:2] / sha

    def _lock_for(self, sha: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(sha, threading.Lock())

    def get(self, sha: str, file_name: str = "") -> Path | None:
        """The cached file of ``sha`` (the one called ``file_name`` when there is one), or None."""
        try:
            key = self._norm(sha)
        except ValueError:
            return None
        folder = self._folder(key)
        if not folder.is_dir():
            return None
        if file_name and (folder / file_name).is_file():
            return folder / file_name
        for path in sorted(folder.glob("*.step")):
            if path.is_file():
                return path
        return None

    def put_download(self, sha: str, file_name: str, writer: Callable[[Path], str],
                     *, part_number: str = "", version: int | None = None) -> Path:
        """Download into the cache unless ``sha`` is already there.

        ``writer(tmp_path)`` writes the bytes and returns their sha256 hex.
        A mismatch deletes the temporary file and raises :class:`HashMismatch`.
        When ``sha`` is cached under another name (two versions with the same bytes), it is
        copied to ``file_name``, so each version has its own file name. Nothing is downloaded.
        """
        key = self._norm(sha)
        name = file_name if file_name.lower().endswith(".step") else file_name + ".step"
        with self._lock_for(key):
            existing = self.get(key, name)
            if existing is not None:
                if existing.name == name:
                    return existing
                copy_tmp = existing.parent / (name + ".tmp")
                shutil.copyfile(existing, copy_tmp)
                os.replace(copy_tmp, existing.parent / name)
                return existing.parent / name
            folder = self._folder(key)
            folder.mkdir(parents=True, exist_ok=True)
            final = folder / name
            tmp = folder / (name + ".tmp")
            try:
                actual = writer(tmp)
                if (actual or "").lower() != key:
                    raise HashMismatch(part_number or name, version)
                os.replace(tmp, final)
            except BaseException:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            return final


# ---------------------------------------------------------------- repository
def _parse_id(file_id: str) -> tuple[str, int | None]:
    """``GB4-MEC-0001`` -> (key, None); ``GB4-MEC-0001@2`` -> (key, 2)."""
    text = (file_id or "").strip()
    pn, sep, ver_text = text.partition("@")
    if not is_part_key(pn):
        raise NotFoundOnServer(file_id)
    if not sep:
        return pn, None
    if not ver_text.isdigit():
        raise NotFoundOnServer(file_id)
    return pn, int(ver_text)


def _version_from(row: dict[str, Any]) -> VersionInfo:
    return VersionInfo(
        id=int(row.get("id") or 0),
        number=int(row.get("number") or 0),
        step_sha256=row.get("step_sha256") or None,
        comment=str(row.get("comment") or ""),
        author=str(row.get("author") or ""),
        created_at=str(row.get("created_at") or ""),
    )


class ApiRepository:
    """Implements :class:`pdm_viewer.repository.base.Repository` over the vault API."""

    is_remote = True

    def __init__(self, base_url: str, cache_dir: str | Path, *,
                 transport: Transport | None = None, use_proposed: bool = False) -> None:
        self._base_url = base_url
        self._transport: Transport = transport if transport is not None else HttpTransport(base_url)
        self._use_proposed = use_proposed
        self._steps = StepCache(Path(cache_dir) / "step")
        self._lock = threading.RLock()
        self._projects: dict[str, list[str]] | None = None
        self._lists: dict[str, tuple[list[dict[str, Any]], bool]] = {}
        self._parts: dict[str, dict[str, Any]] = {}  # key -> part dict (key, project, ...)
        self._details: dict[str, PartDetails] = {}
        self._versions: dict[str, list[VersionInfo]] = {}
        self._categories: tuple[str, ...] | None = None

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def step_cache(self) -> StepCache:
        return self._steps

    # ------------------------------------------------------------------ server calls
    def _get(self, path: str, params: dict[str, str] | None = None, *, subject: str = "") -> Any:
        try:
            return self._transport.get_json(path, params, LIST_TIMEOUT)
        except NotFoundOnServer:
            if subject:
                raise NotFoundOnServer(subject) from None
            raise

    def check_health(self) -> None:
        """Raise the :class:`VaultError` that says why the server cannot be used; no identity needed."""
        try:
            data = self._transport.get_json("/health", None, LIST_TIMEOUT)
        except (NotFoundOnServer, ServerError) as exc:
            if exc.status is not None and exc.status >= 500:
                raise
            data = None  # another web server, http:// to an https port, or a page that is not JSON
        if not (isinstance(data, dict) and data.get("ok")):
            raise Unreachable("the address answered, but not as a vault server. "
                              "Check that it starts with the right http:// or https:// and has the port")

    def health(self) -> bool:
        try:
            self.check_health()
        except VaultError as exc:
            log.info("Health check failed: %s", exc.message)
            return False
        return True

    def me(self) -> Me:
        data = self._get("/me")
        if not isinstance(data, dict):
            raise ServerError(200)
        return Me(
            login=str(data.get("login") or ""),
            name=str(data.get("name") or ""),
            role=str(data.get("role") or ""),
            is_admin=bool(data.get("is_admin", False)),
        )

    def projects(self) -> dict[str, list[str]]:
        with self._lock:
            cached = self._projects
        if cached is None:
            data = self._get("/projects")
            if not isinstance(data, dict):
                raise ServerError(200)
            cached = {str(k): [str(s) for s in (v or [])] for k, v in data.items()}
            with self._lock:
                self._projects = cached
        return {k: list(v) for k, v in cached.items()}

    def known_categories(self) -> tuple[str, ...]:
        """Category codes from the server, else the four built-in ones. No network."""
        with self._lock:
            return self._categories or DEFAULT_CATEGORIES

    def load_categories(self) -> tuple[str, ...]:
        """``GET /categories``; on any failure the codes already known stay. Never raises VaultError."""
        try:
            data = self._get("/categories")
        except VaultError as exc:
            log.info("Categories not loaded (%s)", exc.message)
            return self.known_categories()
        rows = data if isinstance(data, list) else []
        codes = tuple(str(r.get("code")) for r in rows if isinstance(r, dict) and r.get("code"))
        if codes:
            with self._lock:
                self._categories = codes
        return self.known_categories()

    # ------------------------------------------------------------------ listing
    def project_parts(self, code: str) -> PartList:
        """Every part of a project (cached per session).

        Default: ``GET /parts?project=`` (the server caps it at 50, so ``truncated``
        is set at 50 or more). With ``use_proposed``: ``GET /projects/{code}/parts``
        (no cap, details included), falling back to the default on most errors.
        """
        with self._lock:
            cached = self._lists.get(code)
        if cached is None:
            rows: list[dict[str, Any]] | None = None
            truncated = False
            if self._use_proposed:
                try:
                    rows = self._proposed_rows(code)
                except (NotConnected, NotRegistered, Unreachable):
                    raise
                except VaultError as exc:
                    log.info("Proposed /projects/%s/parts failed (%s); using /parts", code, exc.message)
            if rows is None:
                data = self._get("/parts", {"project": code})
                rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
                truncated = len(rows) >= LIST_CAP
            rows.sort(key=lambda r: str(r.get("number", "")))
            with self._lock:
                for row in rows:
                    self._parts[str(row.get("key", ""))] = row
                self._lists[code] = (rows, truncated)
            cached = (rows, truncated)
        rows, truncated = cached
        return PartList([self._entry_from_row(r) for r in rows], truncated)

    def _proposed_rows(self, code: str) -> list[dict[str, Any]]:
        data = self._get(f"/projects/{quote(code, safe='')}/parts")
        if not isinstance(data, list):
            raise ServerError(200)
        rows = [r for r in data if isinstance(r, dict)]
        with self._lock:
            for row in rows:
                pn = str(row.get("key", ""))
                self._details[pn] = PartDetails(
                    locked_by=row.get("locked_by") or None,
                    locked_at=row.get("locked_at") or None,
                    latest_version=row.get("latest_version"),
                    latest_step_sha256=row.get("latest_step_sha256") or None,
                )
        return rows

    def list(self, folder_id: str | None) -> list[FileEntry]:
        text = (folder_id or "").strip("/")
        if not text:
            return [FileEntry(id=code, name=code, path=None, kind="folder")
                    for code in self.projects()]
        code, _, sub = text.partition("/")
        subs = self.projects().get(code)
        if subs is None:
            raise NotFoundOnServer(code)
        if not sub:
            return [FileEntry(id=f"{code}/{name}", name=name, path=None, kind="folder")
                    for name in subs]
        if sub not in subs:
            raise NotFoundOnServer(text)
        return [e for e in self.project_parts(code).items
                if e.vault is not None and e.vault.subassembly == sub]

    # ------------------------------------------------------------------ entries
    def _entry_from_row(self, row: dict[str, Any]) -> FileEntry:
        pn = str(row.get("key", ""))
        with self._lock:
            details = self._details.get(pn)
        return self._make_entry(row, details, None, None)

    def _make_entry(self, row: dict[str, Any] | None, details: PartDetails | None,
                    version: int | None, step_sha: str | None, pn: str = "") -> FileEntry:
        row = row or {}
        pn = str(row.get("key") or pn)
        description = str(row.get("description") or "")
        info = VaultInfo(
            part_number=pn,
            project=str(row.get("project") or ""),
            subassembly=str(row.get("subassembly") or ""),
            kind=str(row.get("kind") or "part"),
            description=description,
            version=version,
            details_loaded=details is not None,
            locked_by=details.locked_by if details else None,
            locked_at=details.locked_at if details else None,
            latest_version=details.latest_version if details else None,
            step_sha256=step_sha if step_sha is not None else (details.latest_step_sha256 if details and version is None else None),
        )
        file_id = pn if version is None else f"{pn}@{version}"
        shown = version if version is not None else info.latest_version
        return FileEntry(id=file_id, name=vault_label(pn, description, shown), path=None,
                         kind="file", vault=info)

    def versions(self, pn: str, refresh: bool = False) -> list[VersionInfo]:
        """History of ``pn``, newest first (cached per session)."""
        with self._lock:
            cached = None if refresh else self._versions.get(pn)
        if cached is None:
            data = self._get(f"/parts/{quote(pn, safe='')}/versions", subject=pn)
            rows = [_version_from(r) for r in data if isinstance(r, dict)] if isinstance(data, list) else []
            cached = sorted(rows, key=lambda v: -v.number)
            with self._lock:
                self._versions[pn] = cached
        return list(cached)

    def details(self, pn: str, refresh: bool = False) -> PartDetails:
        """Lock and latest version of ``pn`` (cached per session)."""
        with self._lock:
            cached = None if refresh else self._details.get(pn)
            known_part = pn in self._parts
        if cached is not None and (not refresh):
            return cached
        data = self._get(f"/parts/{quote(pn, safe='')}", subject=pn)
        if not isinstance(data, dict):
            raise ServerError(200)
        part = data.get("part")
        latest = data.get("latest_version")
        sha: str | None = None
        if latest is not None:
            versions = self.versions(pn, refresh=refresh)
            sha = next((v.step_sha256 for v in versions if v.number == latest), None)
        details = PartDetails(
            locked_by=data.get("locked_by") or None,
            locked_at=data.get("locked_at") or None,
            latest_version=latest,
            latest_step_sha256=sha,
        )
        with self._lock:
            if isinstance(part, dict):
                self._parts[pn] = part
            elif not known_part:
                self._parts.setdefault(pn, {"key": pn})
            self._details[pn] = details
        return details

    def entry(self, file_id: str) -> FileEntry:
        """The entry for ``pn`` or ``pn@v`` with details loaded (network)."""
        pn, version = _parse_id(file_id)
        details = self.details(pn)
        step_sha: str | None = None
        if version is not None:
            found = next((v for v in self.versions(pn) if v.number == version), None)
            if found is None:
                raise NotFoundOnServer(f"{pn} version {format_version(version)}")
            step_sha = found.step_sha256
        with self._lock:
            row = self._parts.get(pn)
        return self._make_entry(row, details, version, step_sha, pn=pn)

    # ------------------------------------------------------------------ files
    def cached_step(self, sha: str) -> Path | None:
        return self._steps.get(sha)

    def fetch(self, file_id: str) -> Path:
        """Local STEP path of ``pn`` (latest) or ``pn@v``; downloads once per hash."""
        pn, version = _parse_id(file_id)
        if version is None:
            latest = self.details(pn).latest_version
            if latest is None:
                raise NoPreview(pn)
            version = latest
        found = next((v for v in self.versions(pn) if v.number == version), None)
        if found is None:
            raise NotFoundOnServer(f"{pn} version {format_version(version)}")
        sha = found.step_sha256
        if not sha:
            raise NoPreview(pn, version)
        name = step_file_name(pn, self._file_name_part(pn), version)
        cached = self._steps.get(sha, name)
        if cached is not None and cached.name == name:
            return cached
        api_path = f"/parts/{quote(pn, safe='')}/versions/{version}/step"

        def writer(tmp: Path) -> str:
            try:
                return self._transport.download(api_path, tmp, DOWNLOAD_TIMEOUT)
            except NotFoundOnServer:
                raise NoPreview(pn, version) from None

        return self._steps.put_download(sha, name, writer, part_number=pn, version=version)

    def _file_name_part(self, pn: str) -> str:
        """The name in a part's file name (the server's ``name``, the slug of the description)."""
        with self._lock:
            row = self._parts.get(pn) or {}
        if not (row.get("name") or row.get("description")):
            self.details(pn)
            with self._lock:
                row = self._parts.get(pn) or {}
        return str(row.get("name") or row.get("description") or "")

    def resolve_part(self, part_name: str) -> FileEntry | None:
        """Entry for a product / file name (or a bare key), from the key and version in it. No network.

        A part file name (``GB4-MEC-0001_Demo-block``, the product name inside an exported STEP)
        points at the latest version; a ``@v2`` name at that version.
        """
        text = (part_name or "").strip()
        if is_part_key(text):
            parsed = (text, None)
        else:
            parsed = part_number_from_name(text, self.known_categories())
        if parsed is None:
            return None
        pn, version = parsed
        with self._lock:
            row = self._parts.get(pn)
            details = self._details.get(pn)
        if row is None:
            slug = name_slug_from_file_name(part_name)
            return FileEntry(id=pn if version is None else f"{pn}@{version}",
                             name=vault_label(pn, slug, version), path=None, kind="file",
                             vault=VaultInfo(part_number=pn, description=slug, version=version))
        return self._make_entry(row, details, version, None, pn=pn)

    def where_used(self, pn: str) -> list[WhereUsed]:
        """Assemblies whose latest version uses ``pn`` (``GET /parts/{key}/where-used``)."""
        data = self._get(f"/parts/{quote(pn, safe='')}/where-used", subject=pn)
        rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
        return [
            WhereUsed(
                assembly=str(r.get("assembly") or ""),
                assembly_version=int(r.get("assembly_version") or 0),
                child_version=int(r.get("child_version") or 0),
                quantity=int(r.get("quantity") or 1),
            )
            for r in rows
        ]

    def invalidate(self) -> None:
        """Drop the session caches (lists, details, versions). Cached files stay."""
        with self._lock:
            self._projects = None
            self._lists.clear()
            self._parts.clear()
            self._details.clear()
            self._versions.clear()
