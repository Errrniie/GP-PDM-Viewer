"""Phase 8 "Done when" against AJ's backend run locally (seeded by tools/seed_server.py).

Source = server, no local files, offscreen MainWindow. Skipped when the backend cannot run.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QMessageBox

from pdm_viewer.config import Settings
from pdm_viewer.repository import ApiRepository
from pdm_viewer.repository.vault_api import HttpTransport
from pdm_viewer.ui.app_context import AppContext
from pdm_viewer.ui.main_window import MainWindow
from tests.server_support import closed_port_url, running_server


class CountingTransport:
    """The real transport, recording every request (shared between windows of one test)."""

    def __init__(self, base_url: str, downloads: list[str] | None = None) -> None:
        self._inner = HttpTransport(base_url)
        self.json_calls: list[str] = []
        self.downloads: list[str] = [] if downloads is None else downloads

    def get_json(self, path, params=None, timeout=5.0):
        self.json_calls.append(path)
        return self._inner.get_json(path, params, timeout)

    def download(self, path, dest, timeout=600.0):
        self.downloads.append(path)
        return self._inner.download(path, dest, timeout)


@pytest.fixture(autouse=True)
def _no_boxes(monkeypatch):
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: 0)
    monkeypatch.setattr(QMessageBox, "exec", lambda self, *a, **k: 0)


def _window(qtbot, tmp_path, url: str, name: str, downloads: list[str] | None = None):
    """A server-mode window with its cache under ``tmp_path / cache`` and a fake Bambu launcher."""
    launches: list[list[str]] = []
    bambu = tmp_path / "bambu-studio.exe"
    bambu.write_bytes(b"")
    settings = Settings(
        repository_source="server",
        server_url=url,
        repository_root="",
        cache_dir=str(tmp_path / "cache"),
        bambu_studio_exe=str(bambu),
        solidworks_exe="",
    )
    context = AppContext(
        settings,
        persist=False,
        launcher=launches.append,
        process_probe=lambda n: [],
        api_repository_factory=lambda u, vault, proposed: ApiRepository(
            u, vault, transport=CountingTransport(u, downloads), use_proposed=proposed
        ),
    )
    win = MainWindow(settings=QSettings(str(tmp_path / f"{name}.ini"), QSettings.Format.IniFormat), context=context)
    win.show_error_dialogs = False
    qtbot.addWidget(win)
    win.show()
    return win, context, launches


def _close(win) -> None:
    started = time.monotonic()
    win.close()
    assert time.monotonic() - started < 10  # closing never waits for a long download


def test_browse_thumbnails_open_print_and_second_run_downloads_nothing(qtbot, tmp_path, seeded_server):
    nums, versions = seeded_server["keys"], seeded_server["versions"]
    downloads: list[str] = []
    win, context, launches = _window(qtbot, tmp_path, seeded_server["url"], "first", downloads)
    panel = win.vault_browser
    assert win.files_dock.windowTitle() == "Vault" and not (tmp_path / "cache" / "vault" / "step").exists()
    qtbot.waitUntil(lambda: panel.tree_model.rowCount() == 1, timeout=15000)
    qtbot.waitUntil(lambda: "Vault: Dev User · engineer" == win.connection_label.text(), timeout=15000)

    # --- browse GB4: every subassembly lists its parts
    expected = {
        "GB4/Pan base": {nums["base"], nums["pin"], nums["top"]},
        "GB4/Tilt mechanism": {nums["plate"], nums["subasm"]},
        "GB4/Laser mount": {nums["laser"]},
    }
    for folder, numbers in expected.items():
        assert panel.select_folder(folder)
        qtbot.waitUntil(lambda n=numbers: {e.id for e in panel.part_rows()} == n, timeout=15000)

    # --- thumbnails for every part that has a version (all rows are visible: show them all)
    assert panel.select_folder("GB4")
    with_version = [pn for pn, v in versions.items() if v]
    assert len(with_version) == 5 and versions[nums["laser"]] is None
    qtbot.waitUntil(lambda: len(panel.part_rows()) == 6, timeout=15000)
    panel.resize(panel.width(), 1400)  # make sure every row counts as visible
    qtbot.waitUntil(
        lambda: all(panel._thumbs.cached(e.vault.step_sha256) for e in panel.part_rows()
                    if e.vault.details_loaded and e.vault.latest_version is not None)
        and sum(1 for e in panel.part_rows() if e.vault.details_loaded) == 6,
        timeout=180000,
    )
    shown = [e for e in panel.part_rows() if e.vault.latest_version is not None]
    assert {e.id for e in shown} == set(with_version)
    placeholder = panel._placeholder_icon.cacheKey()
    for row, entry in enumerate(panel.part_rows()):
        icon_key = panel.parts_model.item(row, 0).icon().cacheKey()
        if entry.vault.latest_version is None:
            assert icon_key == placeholder  # never pushed: no image
        else:
            qtbot.waitUntil(lambda r=row: panel.parts_model.item(r, 0).icon().cacheKey() != placeholder, timeout=30000)

    # --- open the top assembly: loaded, and every leaf part resolves to a seed number
    with qtbot.waitSignal(win.model_loaded, timeout=60000):
        win.open_entry(context.repository.resolve_part(nums["top"]))
    model = win.current_model
    assert model is not None and model.part_count == 4  # base, 2 pins, plate (via the sub-assembly)
    assert win.recent_files() == []
    seed_numbers = set(nums.values())
    for leaf in model.leaf_nodes():
        entry = context.resolve_part(leaf.name, leaf.instance_name)
        assert entry is not None and entry.vault is not None and entry.vault.part_number in seed_numbers
    # The tree's part opens its vault part (latest) through the fetch-in-worker path.
    leaf = model.leaf_nodes()[0]
    first_part = context.resolve_part(leaf.name, leaf.instance_name)
    with qtbot.waitSignal(win.model_loaded, timeout=60000):
        assert win.open_part(leaf.node_id) is not None
    assert win.current_vault_entry is not None
    assert win.current_vault_entry.vault.part_number == first_part.vault.part_number

    # --- print a part: the fake launcher receives a path inside <cache>\vault\step
    assert panel.select_folder("GB4/Pan base")
    qtbot.waitUntil(lambda: nums["base"] in {e.id for e in panel.part_rows()}, timeout=15000)
    assert panel.select_entry(nums["base"])
    win._target_source = "browser"
    win.print_action.trigger()
    qtbot.waitUntil(lambda: len(launches) == 1, timeout=60000)
    step_root = tmp_path / "cache" / "vault" / "step"
    sent = Path(launches[0][-1])
    assert step_root in sent.parents and sent.is_file() and sent.suffix == ".step"
    assert sent.name == "GB4-MEC-0001_Base-plate@v2.step"  # the file name plus the version
    first_downloads = len(downloads)
    assert first_downloads >= 5
    _close(win)

    # --- second run: same cache, a new window and repository: nothing is downloaded
    downloads2: list[str] = []
    win2, context2, launches2 = _window(qtbot, tmp_path, seeded_server["url"], "second", downloads2)
    panel2 = win2.vault_browser
    qtbot.waitUntil(lambda: panel2.tree_model.rowCount() == 1, timeout=15000)
    with qtbot.waitSignal(win2.model_loaded, timeout=60000):
        win2.open_entry(context2.repository.resolve_part(nums["top"]))
    assert win2.current_model.part_count == 4
    assert panel2.select_folder("GB4/Pan base")
    qtbot.waitUntil(lambda: nums["base"] in {e.id for e in panel2.part_rows()}, timeout=15000)
    assert panel2.select_entry(nums["base"])
    win2._target_source = "browser"
    win2.print_action.trigger()
    qtbot.waitUntil(lambda: len(launches2) == 1, timeout=60000)
    assert step_root in Path(launches2[0][-1]).parents
    qtbot.wait(500)
    assert downloads2 == []
    _close(win2)


def test_not_connected_through_tailscale_is_shown_without_blocking(qtbot, tmp_path, backend):
    with running_server(tmp_path / "data", dev_user=None) as url:
        win, context, _ = _window(qtbot, tmp_path, url, "unauth")
        assert win.isEnabled()  # the window is responsive at once; the check runs in the background
        qtbot.waitUntil(lambda: win.vault_browser.error_text() == "Not connected through Tailscale", timeout=15000)
        qtbot.waitUntil(lambda: win.connection_label.text() == "Not connected through Tailscale", timeout=15000)
        assert "Not connected through Tailscale" in win.status_label.text()
        assert context.connection is not None and not context.connection.connected
        _close(win)


def test_unreachable_server_is_shown_without_blocking(qtbot, tmp_path):
    win, _, _ = _window(qtbot, tmp_path, closed_port_url(), "down")
    assert win.isEnabled()
    qtbot.waitUntil(lambda: "Server unreachable: " in win.vault_browser.error_text(), timeout=15000)
    qtbot.waitUntil(lambda: win.connection_label.text() == "Server unreachable", timeout=15000)
    assert "Server unreachable: " in win.connection_label.toolTip()  # the bar is short, the reason is here
    _close(win)
