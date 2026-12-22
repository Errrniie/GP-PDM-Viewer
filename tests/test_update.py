"""Self-update: release packaging, checking, partial download, swapping files in, and the menu."""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from pdm_viewer.update import FILE_LIST, apply, client
from pdm_viewer.update.package import make_release

BIG = os.urandom(600_000)


def make_app(folder: Path, exe: bytes, extra: dict[str, bytes]) -> Path:
    files = {"PDMViewer.exe": exe, "_internal/a.dll": BIG, "_internal/z.dll": BIG[::-1], "_internal/empty.txt": b""}
    files.update(extra)
    for name, data in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return folder


def tree(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


class Release:
    def __init__(self, folder: Path) -> None:
        self.folder, self.ranges, self.sent = folder, True, 0
        release = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                path = release.folder / self.path.lstrip("/")
                if not path.is_file():
                    self.send_error(404)
                    return
                data, status = path.read_bytes(), 200
                wanted = self.headers.get("Range")
                if wanted and release.ranges:
                    first, last = wanted.removeprefix("bytes=").split("-")
                    data, status = data[int(first): int(last) + 1], 206
                if path.suffix == ".zip":
                    release.sent += len(data)
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:
                    pass

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/manifest.json"


@pytest.fixture
def installed(tmp_path) -> Path:
    app = make_app(tmp_path / "installed", b"old exe", {"_internal/gone/old.pyd": b"old module"})
    make_release(app, tmp_path / "old release", "1.0.0")
    (app / "my notes.txt").write_text("mine")  # not shipped by any version
    return app


@pytest.fixture
def release(tmp_path, monkeypatch):
    new = make_app(tmp_path / "new", b"new exe " * 1000, {"_internal/new/added.svg": b"<svg/>"})
    make_release(new, tmp_path / "release", "1.1.0", "Better")
    rel = Release(tmp_path / "release")
    rel.new = new
    monkeypatch.setenv(client.URL_ENV_VAR, rel.url)
    yield rel
    rel.server.shutdown()
    rel.server.server_close()


def test_check_compares_versions(release):
    assert client.check("1.0.9").version == "1.1.0"
    assert client.check("1.1.0") is None
    assert client.check("1.10.0") is None  # numbers, not text


def test_update_downloads_only_changes_and_applies(release, installed):
    update = client.check("1.0.0")
    seen = []
    stage = client.prepare(update, installed, lambda done, total: seen.append((done, total)))
    assert tree(stage) == tree(release.new)
    assert release.sent < 10_000  # the two unchanged 600 KB files were not fetched
    assert seen[-1][0] == seen[-1][1] == release.sent

    apply.apply_files(stage, installed)
    assert tree(installed) == {**tree(release.new), "my notes.txt": b"mine"}  # old.pyd removed, own file kept


def test_server_without_ranges_still_works(release, installed):
    release.ranges = False
    assert tree(client.prepare(client.check("1.0.0"), installed)) == tree(release.new)


def test_damaged_download_is_refused(release, installed):
    before = tree(installed)
    package = release.folder / "PDMViewer-1.1.0.zip"
    update = client.check("1.0.0")
    exe = next(f for f in update.files if f.path == "PDMViewer.exe")
    data = bytearray(package.read_bytes())
    data[exe.offset + 3] ^= 0xFF
    package.write_bytes(data)
    with pytest.raises(client.UpdateError, match="damaged"):
        client.prepare(update, installed)
    assert tree(installed) == before
    assert not any(client.updates_dir().iterdir())


def test_cancel_removes_the_partial_copy(release, installed):
    with pytest.raises(client.UpdateCancelled):
        client.prepare(client.check("1.0.0"), installed, cancelled=lambda: True)
    assert not any(client.updates_dir().iterdir())


def test_unreachable_server_is_an_update_error(monkeypatch):
    monkeypatch.setenv(client.URL_ENV_VAR, "http://127.0.0.1:9/manifest.json")
    with pytest.raises(client.UpdateError, match="Could not check"):
        client.check()


def test_failure_while_applying_restores_the_old_version(release, installed, monkeypatch):
    before = tree(installed)
    stage = client.prepare(client.check("1.0.0"), installed)
    real, calls = os.replace, []

    def failing(src, dst):
        calls.append(dst)
        if len(calls) == 4:
            raise OSError("disk trouble")
        real(src, dst)

    monkeypatch.setattr(apply.os, "replace", failing)
    with pytest.raises(OSError, match="disk trouble"):
        apply.apply_files(stage, installed)
    assert tree(installed) == before


@pytest.mark.parametrize(
    "path", ["../evil.exe", "a/../../b", "/abs", "C:/x", "a\\b", "", "a//b", "a/./b", "x:stream", "a/.. /b", "a."]
)
def test_unsafe_paths_are_refused(release, path):
    manifest = json.loads((release.folder / "manifest.json").read_text())
    manifest["files"][1]["path"] = path
    with pytest.raises(client.UpdateError, match="damaged"):
        client.parse_manifest(json.dumps(manifest).encode(), release.url)


def test_plain_http_is_refused(release):
    data = (release.folder / "manifest.json").read_bytes()
    with pytest.raises(client.UpdateError, match="https"):
        client.parse_manifest(data, "http://example.com/manifest.json")


def test_clean_up_removes_old_copies(tmp_path):
    old = client.updates_dir() / "1.0.0-999999"
    old.mkdir(parents=True)
    client.clean_up(tmp_path)
    assert not old.exists()


def test_apply_main_reports_a_wrong_folder(tmp_path, monkeypatch):
    stage = tmp_path / "updates" / "stage"
    stage.mkdir(parents=True)
    monkeypatch.setattr(apply.sys, "executable", str(stage / "PDMViewer.exe"))
    assert apply.main([str(tmp_path), "--no-start"]) == 1


def test_package_lists_itself(release):
    assert FILE_LIST in json.loads((release.new / FILE_LIST).read_text())


# --------------------------------------------------------------------- UI
@pytest.fixture
def window(qtbot, tmp_path):
    from PySide6.QtCore import QSettings

    from pdm_viewer.config import Settings
    from pdm_viewer.ui.app_context import AppContext
    from pdm_viewer.ui.main_window import MainWindow

    win = MainWindow(
        settings=QSettings(str(tmp_path / "w.ini"), QSettings.Format.IniFormat),
        context=AppContext(Settings(repository_root=str(tmp_path))),
    )
    win.show_error_dialogs = False
    qtbot.addWidget(win)
    return win


def test_check_shows_the_status_bar_button(window, qtbot, release, monkeypatch):
    monkeypatch.setattr(client, "is_frozen", lambda: True)
    assert window.updates.button.isHidden()
    window.updates.check()
    qtbot.waitUntil(lambda: not window.updates.button.isHidden(), timeout=5000)
    assert window.updates.button.text() == "Update to 1.1.0"


def test_source_checkout_never_checks(window, release):
    window.updates.check(manual=True)
    assert not window.updates._checking


def test_start_check_can_be_switched_off(window):
    from pdm_viewer.config import load_settings

    window.updates.auto_action.setChecked(False)
    assert load_settings().check_updates is False


def test_install_hands_over_and_closes(window, qtbot, release, installed, monkeypatch):
    started = []
    monkeypatch.setattr(client, "app_dir", lambda: installed)
    monkeypatch.setattr(client, "start_apply", lambda stage, target, open_viewer: started.append((tree(stage), target)))
    window.show()
    window.updates.available = client.check("1.0.0")
    window.updates.flow.install(window.updates.available)
    qtbot.waitUntil(lambda: bool(started), timeout=10000)
    assert started == [(tree(release.new), installed)]
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
