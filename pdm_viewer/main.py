"""Application entry point.

Usage::

    python -m pdm_viewer.main [FILE] [--repo PATH | --server URL] [--smoke] [--screenshot PATH] [--viewport {gl,native}]
    python -m pdm_viewer.main --pick [--project CODE]
    python -m pdm_viewer.main --part KEY [--version N]

``--repo PATH``: use PATH as the repository folder for this session (not saved; the files
come from that local folder for the session).
``--server URL``: take the files from the vault server at URL for this session (not saved).
``--smoke``: quit with exit code 0 once FILE has loaded (or after 1 s when no
file is given); exit code 2 if the load failed. No modal dialogs are shown.
``--screenshot PATH``: after loading FILE and fitting the view, write the 3D
view to PATH and quit; exit code 3 if the image could not be written.
``--window-screenshot PATH`` (hidden, for documentation / QA): like
``--screenshot`` but grabs the whole main window (docks, toolbar, status bar),
with the 3D view composited in when it can be dumped (native viewport only; the
GL viewport is part of ``QWidget.grab()``).
``--pick [--project CODE]``: pick mode in the Vault panel (the add-in's File > Open).
``--part KEY [--version N]`` (a part key such as ``GB4-MEC-0001``): select that part in the Vault panel and load its STEP.
Only one viewer runs per Windows user: when the viewer pipe exists, a second start forwards its
request (``pick``, ``select``, or ``show`` when it has neither) to the running one and exits with
code 0 (see ``pdm_viewer.link``). ``--smoke`` / screenshot runs neither listen nor forward.
``-V``: print the version.
``--viewport {gl,native}``: 3D view backend for this session. Without the flag
the ``PDM_VIEWER_VIEWPORT`` environment variable applies, then the
``viewport_backend`` setting, then ``gl`` (see ``pdm_viewer.viewer.viewport``).
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, QSettings, QTimer
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from pdm_viewer import __version__, win32_util
from pdm_viewer.link import protocol
from pdm_viewer.link.client import pipe_exists, send_request
from pdm_viewer.viewer.viewport import BACKEND_ENV_VAR, BACKENDS, DEFAULT_BACKEND, set_backend

log = logging.getLogger(__name__)

APP_NAME = "PDM Viewer"
SMOKE_QUIT_MS = 1000
SCREENSHOT_DELAY_MS = 400  # let the window paint before dumping the view
EXIT_LOAD_FAILED = 2
EXIT_SCREENSHOT_FAILED = 3


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="pdm_viewer", description=APP_NAME)
    parser.add_argument("file", nargs="?", default=None, help="STEP file to open at start")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--repo", metavar="PATH", default=None, help="repository folder for this session (not saved)")
    source.add_argument("--server", metavar="URL", default=None, help="vault server URL for this session (not saved)")
    parser.add_argument("--smoke", action="store_true", help="quit after the file has loaded (or after 1 s)")
    parser.add_argument("--screenshot", metavar="PATH", default=None, help="save the 3D view to PATH and quit")
    parser.add_argument("--window-screenshot", metavar="PATH", default=None, help=argparse.SUPPRESS)
    parser.add_argument(
        "--viewport",
        choices=BACKENDS,
        type=str.lower,
        default=None,
        help="3D view backend: gl (default) or native (fallback)",
    )
    request = parser.add_mutually_exclusive_group()
    request.add_argument("--pick", action="store_true", help="pick mode: choose a part, then Open in SolidWorks")
    request.add_argument("--part", metavar="KEY", default=None, help="select this part and load its STEP")
    parser.add_argument("--project", metavar="CODE", default=None, help="with --pick: show this project")
    parser.add_argument("--version", metavar="N", default=None, help="with --part: this version (integer >= 1)")
    parser.add_argument("-V", action="version", version=f"{APP_NAME} {__version__}")
    args, _unknown = parser.parse_known_args(argv)  # unknown args are left for Qt
    if args.project is not None and not args.pick:
        parser.error("--project needs --pick")
    if args.version is not None and args.part is None:
        parser.error("--version needs --part")
    if args.part is not None:
        number = protocol.normalize_part_number(args.part)
        if number is None:
            parser.error(f"--part: not a part key: {args.part}")
        args.part = number
    if args.version is not None:
        try:
            args.version = protocol.parse_version(int(args.version))
        except ValueError:
            parser.error(f"--version: not a version: {args.version}")
    return args


def link_request(args: argparse.Namespace) -> dict:
    """The viewer-pipe request that ``args`` stand for: ``pick``, ``select``, or ``show``."""
    if args.pick:
        return protocol.make_request("pick", project=(args.project or "").strip() or None)
    if args.part:
        return protocol.make_request("select", part_number=args.part, version=args.version)
    return protocol.make_request("show")


def is_automated(args: argparse.Namespace) -> bool:
    """``--smoke`` and screenshot runs: never listen on the pipe and never forward (tests run in parallel)."""
    return bool(args.smoke or args.screenshot or args.window_screenshot)


def forward_to_running_viewer(args: argparse.Namespace, pipe_name: str | None = None) -> bool:
    """Single instance: when a viewer already listens, hand it this start's request; True when it accepted.

    A start with a FILE, ``--repo`` or ``--server`` is a new session and is not forwarded. Any failure
    (a pipe that is not answering, ``ok: false``) returns False so this process starts normally.
    """
    if is_automated(args) or args.file or args.repo or args.server:
        return False
    name = pipe_name or protocol.viewer_pipe_name()
    try:
        if not pipe_exists(name):
            return False
        win32_util.allow_set_foreground_window()  # the running viewer may come to the front
        reply = send_request(name, link_request(args))
    except OSError as exc:
        log.warning("Could not forward to the running viewer: %s", exc)
        return False
    if not reply.get("ok"):
        log.warning("The running viewer refused the request: %s", reply.get("error"))
        return False
    return True


def _qsettings() -> QSettings:
    """QSettings in the registry, or an INI next to PDM_VIEWER_CONFIG when that is set (tests)."""
    from pdm_viewer.config import CONFIG_ENV_VAR  # constant only

    override = os.environ.get(CONFIG_ENV_VAR)
    if override:
        return QSettings(str(Path(override).with_suffix(".qt.ini")), QSettings.Format.IniFormat)
    from pdm_viewer.ui.main_window import default_qsettings

    return default_qsettings()


def select_viewport_backend(cli_choice: str | None, settings) -> str:
    """Choose the viewport backend before the main window is built; returns it.

    Precedence: ``--viewport`` → ``PDM_VIEWER_VIEWPORT`` → the ``viewport_backend``
    setting → ``gl``, regardless of any earlier in-process ``set_backend()`` call.
    Unknown env / setting values are skipped with a note on stderr. This sets the
    process-wide selection in ``pdm_viewer.viewer.viewport`` (``main`` restores the
    previous one when it returns).
    """
    if cli_choice:
        set_backend(cli_choice)
        return cli_choice.strip().lower()
    env = os.environ.get(BACKEND_ENV_VAR, "").strip()
    if env:
        try:
            set_backend(env)
            return env.lower()
        except ValueError:
            print(f"Ignoring {BACKEND_ENV_VAR}={env!r}; expected one of {BACKENDS}", file=sys.stderr)
    configured = getattr(settings, "viewport_backend", DEFAULT_BACKEND) or DEFAULT_BACKEND
    try:
        set_backend(configured)
    except ValueError:
        print(f"Unknown viewport_backend {configured!r} in settings; using {DEFAULT_BACKEND}", file=sys.stderr)
        set_backend(DEFAULT_BACKEND)
        return DEFAULT_BACKEND
    return str(configured).strip().lower()


def grab_window(window, path: Path) -> bool:
    """Save the whole main window to ``path``.

    The GL viewport is captured by ``QWidget.grab()`` itself. The native
    OpenCascade view is not, so when it can be dumped it is painted into its area."""
    image = window.grab().toImage()
    viewport = window.viewport
    if getattr(viewport, "backend", "native") == "native" and viewport.is_ready:
        with tempfile.TemporaryDirectory() as tmp:
            dump = Path(tmp) / "view.png"
            if viewport.screenshot(dump):
                view = QImage(str(dump))
                if not view.isNull():
                    # The grabbed image carries its devicePixelRatio, so the painter
                    # works in logical (widget) coordinates.
                    origin = viewport.mapTo(window, QPoint(0, 0))
                    painter = QPainter(image)
                    painter.drawImage(QRect(origin, viewport.size()), view)
                    painter.end()
    return image.save(str(path))


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = _parse_args(argv)
    if args.server:
        from pdm_viewer.config import validate_server_url

        problem = validate_server_url(args.server)
        if problem:
            print(f"--server: {problem}", file=sys.stderr)
            return 2

    app = QApplication.instance() or QApplication([sys.argv[0], *argv])
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setApplicationVersion(__version__)
    app.setOrganizationName("PDMViewer")

    if forward_to_running_viewer(args):
        return 0

    from pdm_viewer.config import load_settings
    from pdm_viewer.ui.app_context import AppContext

    context = AppContext(load_settings(), repository_root_override=args.repo, server_url_override=args.server)
    previous_backend = set_backend(None)
    set_backend(previous_backend)
    select_viewport_backend(args.viewport, context.settings)
    try:
        return _run(app, args, context)
    finally:
        set_backend(previous_backend)


def _run(app, args: argparse.Namespace, context) -> int:
    from pdm_viewer.ui import theme
    from pdm_viewer.ui.main_window import MainWindow

    theme.apply_theme(app, context.settings.theme)
    window = MainWindow(settings=_qsettings(), context=context)
    context.setParent(window)
    shot_path = args.screenshot or args.window_screenshot
    automated = is_automated(args)
    window.show_error_dialogs = not automated
    window.show()

    def finish(code: int) -> None:
        window.close()
        app.exit(code)

    def on_loaded(_model) -> None:
        if shot_path is not None:
            QTimer.singleShot(SCREENSHOT_DELAY_MS, take_screenshot)
        elif args.smoke:
            QTimer.singleShot(0, lambda: finish(0))

    def take_screenshot() -> None:
        window.viewport.fit_all()
        ok = True
        if args.screenshot is not None:
            ok = window.viewport.screenshot(Path(args.screenshot))
            if not ok:
                print(f"Screenshot failed: {args.screenshot}", file=sys.stderr)
        if args.window_screenshot is not None:
            if not grab_window(window, Path(args.window_screenshot)):
                print(f"Window screenshot failed: {args.window_screenshot}", file=sys.stderr)
                ok = False
        finish(0 if ok else EXIT_SCREENSHOT_FAILED)

    def on_failed(message: str) -> None:
        if automated:
            print(message, file=sys.stderr)
            QTimer.singleShot(0, lambda: finish(EXIT_LOAD_FAILED))

    window.model_loaded.connect(on_loaded)
    window.load_failed.connect(on_failed)

    if not automated:
        _start_link(window, args)
        # A start on behalf of SolidWorks or with a file shows only the status bar button, no question.
        window.updates.start(ask=not (args.pick or args.part or args.file))

    if args.file:
        window.open_file(Path(args.file))
    elif shot_path is not None:
        QTimer.singleShot(SCREENSHOT_DELAY_MS, take_screenshot)
    elif args.smoke:
        QTimer.singleShot(SMOKE_QUIT_MS, lambda: finish(0))

    return app.exec()


def _start_link(window, args: argparse.Namespace) -> None:
    """Listen on the viewer pipe (when no other viewer owns it) and handle this start's own request."""
    from pdm_viewer.link.server import ViewerPipeServer

    server = ViewerPipeServer(window)
    server.show_requested.connect(window.bring_to_front)
    server.pick_requested.connect(window.enter_pick_mode)
    server.select_requested.connect(window.select_part)
    if not server.listen(protocol.viewer_pipe_name()):
        log.warning("The viewer pipe is not available; the add-in cannot reach this window")
    window.link_server = server
    # Heartbeats to the session agent (vault mode only; silent while its pipe is absent) and goodbye on exit.
    app = QApplication.instance()
    if app is not None:
        app.aboutToQuit.connect(window.context.shutdown_agent)
    window.context.start_agent_heartbeats()
    if args.pick:
        QTimer.singleShot(0, lambda: window.enter_pick_mode(args.project or ""))
    elif args.part:
        QTimer.singleShot(0, lambda: window.select_part(args.part, args.version))


if __name__ == "__main__":
    from pdm_viewer import logfile

    logfile.start()
    raise SystemExit(main())
