"""Application services shared by the main window (plan phases 4-6).

``AppContext`` owns the :class:`~pdm_viewer.config.Settings`, the active
repository, the tessellation cache, and the factories for the CAD editor and
print launchers. It keeps ``MainWindow`` free of service construction, and
lets tests inject fakes (``editor_factory``, ``printer_factory``,
``cache_factory``, ``repository_factory``) and a scratch settings file.

The default launcher factories can also be fed lower-level fakes without
replacing the factories: ``launcher`` (process start), ``process_probe``,
``com_connector`` (SolidWorks COM), ``bambu_config_path``,
``bring_window_to_front`` (hwnd) and ``activate_process_window`` (pids).
"""

from __future__ import annotations

import dataclasses
import logging
import queue
import subprocess
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from pdm_viewer import config
from pdm_viewer.cache import DEFAULT_MAX_BYTES, TESSELLATION_SUBDIR, TessellationCache
from pdm_viewer.cad_editor import CadEditor, ComJobGuard, EditorNotConfigured, SolidWorksEditor
from pdm_viewer.config import Settings
from pdm_viewer.link.addin import AddinLink, OpenManyResult, open_in_solidworks, open_many_in_solidworks
from pdm_viewer.link.agent import AgentError, AgentLink, AgentState
from pdm_viewer.model.entry import FileEntry
from pdm_viewer.printing import BambuStudioPrinter, PrintService
from pdm_viewer.repository import ApiRepository, LocalFolderRepository
from pdm_viewer.net import diagnose
from pdm_viewer.repository.vault_api import Unreachable, VaultError, vault_label

log = logging.getLogger(__name__)

EditorFactory = Callable[[str], CadEditor]
PrinterFactory = Callable[[str], PrintService]
CacheFactory = Callable[[Settings], "TessellationCache | None"]
RepositoryFactory = Callable[[Path], Any]
ApiRepositoryFactory = Callable[[str, Path, bool], Any]
"""``(server_url, <cache_dir>\vault, use_proposed)`` -> an ``ApiRepository`` (or a fake)."""
BACKGROUND_THREADS = 4
AGENT_HEARTBEAT_MS = 60_000
AGENT_GOODBYE_JOIN_SECONDS = 1.5


def default_cache_factory(settings: Settings) -> TessellationCache | None:
    r"""``<cache_dir>\tessellation`` with the 2 GiB LRU limit (same as ``cache.default_cache``)."""
    if not settings.cache_dir.strip():
        return None
    return TessellationCache(Path(settings.cache_dir) / TESSELLATION_SUBDIR, max_bytes=DEFAULT_MAX_BYTES)


def human_size(num_bytes: int) -> str:
    """``1536 -> "1.5 KB"``; binary units, one decimal (none for bytes)."""
    value = float(num_bytes)
    for unit in ("bytes", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} bytes" if unit == "bytes" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"  # pragma: no cover


@dataclasses.dataclass(frozen=True)
class ConnectionState:
    """Result of a ``/health`` + ``/me`` check: who is connected, or why not."""

    connected: bool
    name: str = ""
    login: str = ""
    role: str = ""
    is_admin: bool = False
    error: str = ""

    @property
    def short_text(self) -> str:
        """:attr:`text` for the status bar: ``Server unreachable`` without the reason."""
        if not self.connected and self.error.startswith(Unreachable.SUMMARY):
            return Unreachable.SUMMARY
        return self.text

    @property
    def text(self) -> str:
        """``Vault: Dev User · engineer`` (``· admin`` for admins) or the error text."""
        if not self.connected:
            return self.error or Unreachable.SUMMARY
        who = self.name or self.login or "connected"
        parts = [f"Vault: {who}"]
        if self.role:
            parts.append(self.role)
        if self.is_admin:
            parts.append("admin")
        return " · ".join(parts)


def probe_connection(repo: Any) -> ConnectionState:
    """Health + me against ``repo`` (network: call from a worker thread). Never raises."""
    try:
        repo.check_health()
        me = repo.me()
    except VaultError as exc:
        return ConnectionState(False, error=exc.message)
    except Exception as exc:  # noqa: BLE001 - a fake or broken repository must not kill the worker
        log.exception("Connection check failed")
        return ConnectionState(False, error=str(exc) or type(exc).__name__)
    return ConnectionState(True, name=me.name, login=me.login, role=me.role, is_admin=me.is_admin)


def log_connection(url: str, state: ConnectionState) -> None:
    """The result of a check in the log; when nothing usable answered, also each step of the connection."""
    if state.connected:
        log.info("Connection: connected to %s as %s", url, state.role or "no role")
        return
    log.warning("Connection: %s: %s", url, state.text)
    if state.error.startswith(Unreachable.SUMMARY) and log.isEnabledFor(logging.INFO):

        def work() -> None:
            for line in diagnose(url):
                log.info("Diagnosis: %s", line)

        threading.Thread(target=work, name="pdm-diagnose", daemon=True).start()


def default_api_repository_factory(server_url: str, vault_dir: Path, use_proposed: bool) -> ApiRepository:
    return ApiRepository(server_url, vault_dir, use_proposed=use_proposed)


class AppContext(QObject):
    """Settings + repository + cache + launcher factories.

    Signals:
        repository_changed(object): the repository was rebuilt (``None`` when the
            root folder is missing; ``repository_message`` then says why).
        settings_changed(object): new ``Settings`` were applied.
        edit_finished(object, object, object): ``(entry, result, error)`` for an
            :meth:`open_in_editor` call, **always emitted on the GUI thread** (the
            thread this object lives in). Success: ``result`` is an ``EditResult``
            (or ``None`` from a fake editor) and ``error`` is ``None``. Failure:
            ``result`` is ``None`` and ``error`` is the exception.
        connection_changed(ConnectionState): outcome of :meth:`check_connection` (GUI thread).

    In server mode (``repository_source == "server"``) ``repository`` is an
    :class:`~pdm_viewer.repository.ApiRepository`; every method of it except ``resolve_part``,
    ``cached_step`` and ``step_cache`` may do network I/O, so use it only through
    :meth:`run_in_background`.
    """

    repository_changed = Signal(object)
    settings_changed = Signal(object)
    edit_finished = Signal(object, object, object)
    connection_changed = Signal(object)
    _edit_done = Signal(object, object, object)  # may be emitted from a worker thread
    _job_done = Signal(object, object, object)  # (callback, result, error); from a worker thread
    agent_changed = Signal(object)
    agent_reconnect_finished = Signal(object, object)
    _agent_beat = Signal(bool, object)  # (pipe present, AgentState or None); from a worker thread
    _agent_reconnected = Signal(object, object)  # (AgentState or None, error text or None); from a worker thread

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        repository_root_override: str | Path | None = None,
        persist: bool = True,
        editor_factory: EditorFactory | None = None,
        printer_factory: PrinterFactory | None = None,
        cache_factory: CacheFactory | None = None,
        repository_factory: RepositoryFactory | None = None,
        api_repository_factory: ApiRepositoryFactory | None = None,
        server_url_override: str | None = None,
        launcher: Callable[[list[str]], Any] | None = None,
        process_probe: Callable[[str], Sequence[int]] | None = None,
        com_connector: Callable[[], Any] | None = None,
        bambu_config_path: str | Path | None = None,
        bring_window_to_front: Callable[[int], bool] | None = None,
        activate_process_window: Callable[[Sequence[int]], bool] | None = None,
        addin_link: AddinLink | None = None,
        agent_link: AgentLink | None = None,
        link_options: dict[str, Any] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._addin_link = addin_link
        self._agent_link = agent_link
        self.agent_present = False
        """The agent's pipe existed at the last heartbeat (Reconnect is offered only then)."""
        self.agent_state: AgentState | None = None
        self.agent_busy = False  # a Reconnect is running
        self._agent_enabled = False  # start_agent_heartbeats() was called (never in tests unless asked)
        self._agent_active = False  # heartbeats currently run (enabled and in server mode)
        self._agent_sent = False  # a heartbeat was accepted, so goodbye is due
        self._agent_beating = False
        self._agent_timer: QTimer | None = None
        self._link_options = dict(link_options or {})
        """Extra keyword arguments for ``open_in_solidworks`` (``wait_seconds``, ``poll_interval``,
        ``pipe_probe``, ``sleep``): tests use short waits and fake probes."""
        self.settings: Settings = settings if settings is not None else config.load_settings()
        self.persist = persist
        self._launcher = launcher
        self._process_probe = process_probe
        self._com_connector = com_connector
        self._bambu_config_path = bambu_config_path
        self._bring_window_to_front = bring_window_to_front
        self._activate_process_window = activate_process_window
        self.solidworks_guard = ComJobGuard()
        """Shared by every default editor (one is built per ``editor()`` call): one SolidWorks request at a time."""
        self._editor_factory: EditorFactory = editor_factory or self._default_editor
        self._printer_factory: PrinterFactory = printer_factory or self._default_printer
        self.bambu_hint_shown_this_session = False
        """Set by ``ui.hints.show_bambu_single_instance_hint``: the hint appears at most once per run."""
        self._edit_done.connect(self._relay_edit_done)
        self._job_done.connect(self._relay_job_done)
        self._agent_beat.connect(self._on_agent_beat)
        self._agent_reconnected.connect(self._on_agent_reconnected)
        self._jobs: queue.SimpleQueue = queue.SimpleQueue()
        self._job_threads: list[threading.Thread] = []
        self._jobs_lock = threading.Lock()
        self._jobs_closed = False
        self._connection_seq = 0
        self.connection: ConnectionState | None = None
        """Last result of :meth:`check_connection` for the current repository (None = unknown yet)."""
        self._cache_factory: CacheFactory = cache_factory or default_cache_factory
        self._repository_factory: RepositoryFactory = repository_factory or LocalFolderRepository
        self._api_repository_factory: ApiRepositoryFactory = api_repository_factory or default_api_repository_factory
        self._session_root: str | None = str(repository_root_override) if repository_root_override else None
        # --server URL: server mode for this session; --repo PATH: folder mode for this session.
        self._session_server_url: str | None = server_url_override.strip() if server_url_override else None
        self._session_source: str | None = (
            "server" if self._session_server_url else ("folder" if self._session_root is not None else None)
        )
        self.repository: Any = None
        self.repository_message = ""
        self.cache: TessellationCache | None = None
        self._build_cache()
        self._build_repository()

    # ---------------------------------------------------------------- roots
    @property
    def repository_root(self) -> str:
        """The root in use: the session override (``--repo``) or ``settings.repository_root``."""
        return self._session_root if self._session_root is not None else self.settings.repository_root

    @property
    def repository_source(self) -> str:
        """``"folder"`` or ``"server"``: the session choice (``--server`` / ``--repo``) or the setting."""
        if self._session_source is not None:
            return self._session_source
        return config.normalize_repository_source(self.settings.repository_source)

    @property
    def is_server(self) -> bool:
        return self.repository_source == "server"

    @property
    def server_url(self) -> str:
        """The vault server in use: the ``--server`` URL for this session, else the setting."""
        text = self._session_server_url if self._session_server_url is not None else self.settings.server_url
        return text.strip().rstrip("/")

    @property
    def vault_cache_dir(self) -> Path:
        """``<cache_dir>/vault`` (STEP files in ``step``, thumbnails in ``thumbs``)."""
        base = self.settings.cache_dir.strip() or config.default_cache_dir()
        return Path(base) / "vault"

    def _build_repository(self) -> None:
        self._build_repository_now()
        self._sync_agent()

    def _build_repository_now(self) -> None:
        self.connection = None
        self._connection_seq += 1  # a check still running belongs to the old repository
        if self.is_server:
            self._build_api_repository()
            return
        root = self.repository_root.strip()
        self.repository = None
        if not root:
            self.repository_message = "No repository folder is set."
        elif not Path(root).is_dir():
            self.repository_message = f"Repository folder not found:\n{root}"
        else:
            try:
                self.repository = self._repository_factory(Path(root))
                self.repository_message = ""
            except Exception as exc:  # noqa: BLE001 - never crash on a bad root
                log.exception("Cannot open repository %s", root)
                self.repository_message = f"Cannot open repository folder {root}: {exc}"
        self.repository_changed.emit(self.repository)

    def _build_api_repository(self) -> None:
        problem = config.validate_server_url(self.server_url)
        self.repository = None
        if problem:
            self.repository_message = problem
        else:
            try:
                self.repository = self._api_repository_factory(
                    self.server_url, self.vault_cache_dir, bool(self.settings.use_proposed_endpoints)
                )
                self.repository_message = ""
            except Exception as exc:  # noqa: BLE001 - never crash on a bad URL
                log.exception("Cannot open vault repository %s", self.server_url)
                self.repository_message = f"Cannot open the vault server {self.server_url}: {exc}"
        self.repository_changed.emit(self.repository)

    def set_repository_root(self, root: str | Path) -> None:
        """Use ``root`` from now on: saved in the settings, added to the recent roots, repository rebuilt."""
        text = str(Path(root))
        self._session_root = None
        self._session_source = None
        self._session_server_url = None
        self.settings.repository_source = "folder"  # choosing a folder means the files come from it
        self.settings.repository_root = text
        config.add_recent_root(self.settings, text)
        self.save()
        self._build_repository()

    def use_server_for_session(self) -> str:
        """Switch this session to the vault server when the files come from a folder (never saved).

        Returns ``""`` when the vault is (now) the source and a repository exists, else the message
        to show (no valid server URL, or the repository could not be built).
        """
        if not self.is_server:
            problem = config.validate_server_url(self.settings.server_url.strip().rstrip("/"))
            if problem:
                return f"Cannot open the vault: {problem}"
            self._session_source = "server"
            self._session_server_url = None
            self._build_repository()
        if self.repository is None:
            return self.repository_message or "The vault server is not available."
        return ""

    def recent_roots(self) -> list[str]:
        return list(self.settings.recent_repository_roots)

    # --------------------------------------------------------------- settings
    def save(self) -> Path | None:
        if not self.persist:
            return None
        try:
            return config.save_settings(self.settings)
        except OSError:
            log.exception("Could not save settings")
            return None

    def apply_settings(self, new: Settings) -> set[str]:
        """Adopt ``new`` (from the settings dialog), save, and rebuild what changed.

        Returns the names of the changed fields.
        """
        old = self.settings
        changed = {f.name for f in dataclasses.fields(Settings) if getattr(old, f.name) != getattr(new, f.name)}
        self.settings = dataclasses.replace(new)
        if "repository_root" in changed and new.repository_root.strip():
            config.add_recent_root(self.settings, new.repository_root)
        self.save()
        if "cache_dir" in changed:
            self._build_cache()
        rebuild = False
        if "repository_root" in changed:
            self._session_root = None
            rebuild = True
        if "repository_source" in changed:
            self._session_source = None
            self._session_server_url = None
            rebuild = True
        if "server_url" in changed:
            self._session_server_url = None
            if self._session_source == "server":
                self._session_source = None
            rebuild = True
        if self.is_server and ("use_proposed_endpoints" in changed or "cache_dir" in changed):
            rebuild = True
        if rebuild:
            self._build_repository()
        self.settings_changed.emit(self.settings)
        return changed

    # ------------------------------------------------------------- background
    def run_in_background(self, fn: Callable[[], Any], on_done: Callable[[Any, Any], None]) -> None:
        """Run ``fn()`` on a worker thread; call ``on_done(result, error)`` on the GUI thread.

        ``error`` is the exception ``fn`` raised (``result`` is then None), else None. Delivery
        is a queued signal; if this context was deleted meanwhile the callback is never called.
        The workers are daemon threads (at most ``BACKGROUND_THREADS``); jobs started after
        :meth:`close_background` are ignored.
        """
        with self._jobs_lock:
            if self._jobs_closed:
                return
            self._jobs.put((fn, on_done))
            if len(self._job_threads) < BACKGROUND_THREADS:
                thread = threading.Thread(target=self._job_loop, name="pdm-background", daemon=True)
                self._job_threads.append(thread)
                thread.start()

    def _job_loop(self) -> None:  # executes in a worker thread
        while True:
            job = self._jobs.get()
            if job is None:
                return
            fn, on_done = job
            result: Any = None
            error: BaseException | None = None
            try:
                result = fn()
            except BaseException as exc:  # noqa: BLE001 - delivered to the callback
                error = exc
            try:
                self._job_done.emit(on_done, result, error)
            except RuntimeError:  # this object was deleted while the job ran
                log.debug("AppContext gone before a background job finished")
                return

    @Slot(object, object, object)
    def _relay_job_done(self, on_done: object, result: object, error: object) -> None:
        try:
            on_done(result, error)  # type: ignore[operator]
        except RuntimeError:  # the callback's owner (a widget) was deleted meanwhile
            log.debug("Background callback target deleted", exc_info=True)

    def close_background(self) -> None:
        """Stop the worker threads after their current job; later jobs are ignored."""
        with self._jobs_lock:
            self._jobs_closed = True
            for _ in self._job_threads:
                self._jobs.put(None)

    # ------------------------------------------------------------------ agent
    @property
    def agent_link(self) -> AgentLink:
        """The link to the session agent (``GoosePdm.Agent.<USERNAME>``)."""
        if self._agent_link is None:
            self._agent_link = AgentLink()
        return self._agent_link

    def start_agent_heartbeats(self) -> None:
        """Turn the agent link on: heartbeats now and every 60 s while the source is the vault server.

        Off until called (``main`` calls it for a normal run; tests only when they inject a fake link).
        """
        self._agent_enabled = True
        self._sync_agent()

    def _sync_agent(self) -> None:
        want = self._agent_enabled and self.is_server and not self._jobs_closed
        if want and not self._agent_active:
            self._agent_active = True
            if self._agent_timer is None:
                self._agent_timer = QTimer(self)
                self._agent_timer.setInterval(AGENT_HEARTBEAT_MS)
                self._agent_timer.timeout.connect(self.agent_heartbeat_now)
            self._agent_timer.start()
        elif not want and self._agent_active:
            self._agent_active = False
            if self._agent_timer is not None:
                self._agent_timer.stop()
            self._send_goodbye(wait=False)  # left the vault mode: this program no longer needs the vault
            self._set_agent(False, None)
            return
        if self._agent_active:
            self.agent_heartbeat_now()

    def agent_heartbeat_now(self) -> None:
        """One heartbeat on a worker thread (skipped while the previous one is still running)."""
        if not self._agent_active or self._agent_beating:
            return
        self._agent_beating = True
        link = self.agent_link

        def work() -> None:
            present, state = False, None
            try:
                present = link.present()
                if present:
                    state = link.heartbeat()
            except Exception:  # noqa: BLE001 - a broken probe must not kill the thread
                log.debug("Agent heartbeat crashed", exc_info=True)
            try:
                self._agent_beat.emit(present, state)
            except RuntimeError:  # this object was deleted meanwhile
                pass

        threading.Thread(target=work, name="pdm-agent-heartbeat", daemon=True).start()

    @Slot(bool, object)
    def _on_agent_beat(self, present: bool, state: object) -> None:
        self._agent_beating = False
        if not self._agent_active:
            return
        if state is not None:
            self._agent_sent = True
        self._set_agent(present, state if isinstance(state, AgentState) else None)

    def _set_agent(self, present: bool, state: AgentState | None) -> None:
        if present == self.agent_present and state == self.agent_state:
            return
        self.agent_present = present
        self.agent_state = state
        self.agent_changed.emit(state)

    def reconnect_agent(self) -> bool:
        """Reconnect button: ``connect`` + ``status`` polling on a worker thread (False when one is running).

        Ends with ``agent_reconnect_finished(state, error)`` (GUI thread), then re-runs the
        ``/health`` + ``/me`` check.
        """
        if self.agent_busy:
            return False
        self.agent_busy = True
        link = self.agent_link

        def work() -> None:
            state: AgentState | None = None
            error: str | None = None
            try:
                state = link.connect()
            except AgentError as exc:
                error = str(exc)
            except Exception as exc:  # noqa: BLE001
                log.exception("Agent reconnect failed")
                error = str(exc) or type(exc).__name__
            try:
                self._agent_reconnected.emit(state, error)
            except RuntimeError:
                pass

        threading.Thread(target=work, name="pdm-agent-connect", daemon=True).start()
        return True

    @Slot(object, object)
    def _on_agent_reconnected(self, state: object, error: object) -> None:
        self.agent_busy = False
        if isinstance(state, AgentState):
            self._set_agent(True, state)
        self.agent_reconnect_finished.emit(state, error)
        self.check_connection()
        self.agent_heartbeat_now()

    def _send_goodbye(self, wait: bool) -> None:
        if not self._agent_sent:
            return
        self._agent_sent = False
        thread = threading.Thread(target=self.agent_link.goodbye, name="pdm-agent-goodbye", daemon=True)
        thread.start()
        if wait:
            thread.join(AGENT_GOODBYE_JOIN_SECONDS)

    def shutdown_agent(self) -> None:
        """Clean exit: stop heartbeats and say goodbye (bounded wait; safe to call twice)."""
        self._agent_enabled = False
        self._agent_active = False
        if self._agent_timer is not None:
            self._agent_timer.stop()
        self._send_goodbye(wait=True)

    def check_connection(self) -> None:
        """Server mode: ``/health`` + ``/me`` in the background, then ``connection_changed``.

        When connected, the category codes are refreshed too (``load_categories``).

        Does nothing in folder mode. A result that arrives after the repository was rebuilt is dropped.
        """
        repo = self.repository
        if repo is None or not self.is_server:
            return
        self._connection_seq += 1
        seq = self._connection_seq

        url = self.server_url
        log.info("Connection: checking %s", url)

        def done(result: Any, error: Any) -> None:
            if seq != self._connection_seq or repo is not self.repository:
                return
            state = result if isinstance(result, ConnectionState) else ConnectionState(False, error=str(error))
            log_connection(url, state)
            self.connection = state
            self.connection_changed.emit(state)
            # A job of its own: the status must not wait for it.
            load = getattr(repo, "load_categories", None)
            if state.connected and load is not None:
                self.run_in_background(load, lambda _result, _error: None)

        self.run_in_background(lambda: probe_connection(repo), done)

    # ------------------------------------------------------------------ cache
    def _build_cache(self) -> None:
        try:
            self.cache = self._cache_factory(self.settings)
        except Exception:  # noqa: BLE001 - loading must work without a cache
            log.exception("Tessellation cache unavailable")
            self.cache = None

    def cache_size(self) -> int:
        if self.cache is None:
            return 0
        try:
            return self.cache.size_bytes()
        except OSError:
            log.exception("Cannot measure the cache")
            return 0

    def clear_cache(self) -> None:
        if self.cache is not None:
            self.cache.clear()

    # -------------------------------------------------------------- launchers
    def _default_editor(self, exe: str) -> SolidWorksEditor:
        return SolidWorksEditor(
            exe,
            self._launcher or subprocess.Popen,
            reuse_running=self.settings.reuse_running_solidworks,
            com_connector=self._com_connector,
            process_probe=self._process_probe,
            bring_to_front=self._bring_window_to_front,
            com_guard=self.solidworks_guard,
        )

    def _default_printer(self, exe: str) -> BambuStudioPrinter:
        return BambuStudioPrinter(
            exe,
            self._launcher or subprocess.Popen,
            detect_running=True,
            process_probe=self._process_probe,
            config_path=self._bambu_config_path,
            activate_window=self._activate_process_window,
            hint_dismissed=self.settings.bambu_hint_dismissed,
        )

    def editor(self) -> CadEditor:
        """A CAD editor for the current SolidWorks path and settings (built on each call)."""
        return self._editor_factory(self.settings.solidworks_exe)

    def printer(self) -> PrintService:
        """A print service for the current Bambu Studio path and settings (built on each call)."""
        return self._printer_factory(self.settings.bambu_studio_exe)

    def open_in_editor(self, entry: FileEntry) -> Future:
        """Open ``entry`` in the CAD editor without blocking the GUI; returns the ``Future``.

        Raises ``FileNotFoundError`` / ``EditorNotConfigured`` synchronously (nothing
        was started). Every other outcome is reported exactly once through
        :attr:`edit_finished` on the GUI thread. When the editor finishes at once
        ("Reuse running SolidWorks" off, so a plain launch on this thread; or an
        editor without ``open_async``, which is called synchronously) the signal is
        emitted **before this method returns** and the returned future is already
        done. With reuse on, the process probe and any COM work run on a worker
        thread and the signal arrives later (at most about 15 s), even when the
        outcome is a plain launch because SolidWorks was not running.
        """
        editor = self.editor()
        open_async = getattr(editor, "open_async", None)
        if open_async is not None:
            return open_async(entry, lambda result, error: self._post_edit_done(entry, result, error))
        future: Future = Future()
        try:
            result = editor.open(entry)
        except (FileNotFoundError, EditorNotConfigured):
            raise
        except Exception as exc:  # noqa: BLE001 - reported through the signal
            future.set_exception(exc)
            self._post_edit_done(entry, None, exc)
        else:
            future.set_result(result)
            self._post_edit_done(entry, result, None)
        return future

    def open_many_in_editor(
        self,
        entries: Sequence[FileEntry],
        *,
        on_file: Callable[[int, FileEntry], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[tuple[FileEntry, Any, BaseException | None]]:
        """Open several local files one after the other (BLOCKS: worker thread only).

        ``(entry, result, error)`` per file; :class:`EditorNotConfigured` is raised.
        """
        editor = self.editor()
        open_many = getattr(editor, "open_many", None)
        if open_many is not None:
            return open_many(entries, on_file=on_file, cancelled=cancelled)
        outcome: list[tuple[FileEntry, Any, BaseException | None]] = []
        for index, entry in enumerate(entries):
            if on_file is not None:
                on_file(index, entry)
            try:
                outcome.append((entry, editor.open(entry), None))
            except EditorNotConfigured:
                raise
            except Exception as exc:  # noqa: BLE001 - reported per file
                outcome.append((entry, None, exc))
        return outcome

    def _post_edit_done(self, entry: FileEntry, result: object, error: object) -> None:
        # GUI thread: delivered directly. Worker thread: queued to the GUI thread by Qt.
        try:
            self._edit_done.emit(entry, result, error)
        except RuntimeError:  # this object was deleted while the editor worked
            log.debug("AppContext gone before the editor finished")

    @Slot(object, object, object)
    def _relay_edit_done(self, entry: object, result: object, error: object) -> None:
        self.edit_finished.emit(entry, result, error)

    @property
    def addin_link(self) -> AddinLink:
        """The link to the Goose PDM add-in (``GoosePdm.Addin.<USERNAME>``)."""
        if self._addin_link is None:
            self._addin_link = AddinLink()
        return self._addin_link

    def open_in_solidworks_via_addin(
        self,
        part_number: str,
        version: int | None = None,
        *,
        on_progress: Callable[[int], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> str:
        """Edit flow for a vault part (BLOCKS up to the wait: worker thread only). See ``link.addin``."""
        return open_in_solidworks(
            part_number,
            version,
            solidworks_exe=self.settings.solidworks_exe,
            process_probe=self._process_probe,
            launcher=self._launcher,
            on_progress=on_progress,
            cancelled=cancelled,
            link=self.addin_link,
            **self._link_options,
        )

    def open_many_via_addin(
        self,
        parts: Sequence[tuple[str, int | None]],
        *,
        on_part: Callable[[int, str], None] | None = None,
        on_progress: Callable[[int], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> OpenManyResult:
        """:meth:`open_in_solidworks_via_addin` for several parts, one after the other (worker thread only)."""
        return open_many_in_solidworks(
            parts,
            on_part=on_part,
            solidworks_exe=self.settings.solidworks_exe,
            process_probe=self._process_probe,
            launcher=self._launcher,
            on_progress=on_progress,
            cancelled=cancelled,
            link=self.addin_link,
            **self._link_options,
        )

    def dismiss_bambu_hint(self) -> None:
        """Never show the Bambu Studio single-instance hint again (saved)."""
        self.settings.bambu_hint_dismissed = True
        self.save()

    # ------------------------------------------------------------- resolution
    def resolve_part(self, *names: str) -> FileEntry | None:
        """First match of ``repository.resolve_part`` over ``names`` (empty names skipped)."""
        repo = self.repository
        if repo is None:
            return None
        for name in names:
            if not name:
                continue
            try:
                entry = repo.resolve_part(name)
            except (OSError, ValueError):
                log.exception("resolve_part(%r) failed", name)
                entry = None
            if entry is not None:
                return entry
        return None

    def vault_text(self, entry: FileEntry) -> str:
        """``vault GB4-MEC-0001  Demo block  · 0003 (locked by dev@local)`` for a vault entry (details when known)."""
        info = entry.vault
        if info is None:
            return entry.id
        version = info.version if info.version is not None else info.latest_version
        text = "vault " + vault_label(info.part_number, info.description, version)
        if version is None and info.details_loaded:
            text += " (no version yet)"
        if info.locked_by:
            text += f" (locked by {info.locked_by})"
        return text

    def entry_for_path(self, path: Path) -> FileEntry:
        """A FileEntry for a local file: the repository's entry when it lies inside the root, else ad hoc."""
        path = Path(path)
        repo = self.repository
        root = getattr(repo, "root", None)
        if repo is not None and root is not None:
            try:
                rel = path.resolve().relative_to(Path(root))
                return repo.entry(rel.as_posix())
            except (ValueError, OSError):
                pass
        return FileEntry(id=str(path), name=path.stem, path=path, kind="file")

    def relative_display(self, entry: FileEntry) -> str:
        """``parts\\GB4-PRT-0002.step`` for files inside the root, else the full path."""
        if entry.vault is not None:
            return self.vault_text(entry)
        root = getattr(self.repository, "root", None)
        if entry.path is None:
            return entry.id
        if root is not None:
            try:
                return str(Path(entry.path).resolve().relative_to(Path(root)))
            except ValueError:
                pass
        return str(entry.path)
