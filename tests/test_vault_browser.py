"""VaultBrowserPanel against a fake repository (no network, no server)."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QMessageBox

from pdm_viewer.config import Settings
from pdm_viewer.model.entry import FileEntry, VaultInfo
from pdm_viewer.repository.vault_api import (
    NotConnected,
    PartDetails,
    PartList,
    Unreachable,
    VersionInfo,
)
from pdm_viewer.ui.app_context import AppContext
from pdm_viewer.ui.part_details import PartDetailsDialog
from pdm_viewer.ui.thumbnail_service import ThumbnailService
from pdm_viewer.ui.vault_browser import TRUNCATED_TEXT, VaultBrowserPanel
from pdm_viewer.viewer.thumbnail import ThumbnailCache

FIXTURES = Path(__file__).parent / "fixtures"


def _sha(n: int) -> str:
    return f"{n:02x}" * 32


class FakeRepo:
    """The slice of ApiRepository the panel uses; counts calls; can be told to fail."""

    is_remote = True
    base_url = "http://fake:1"

    def __init__(self, parts: int = 3, truncated: bool = False) -> None:
        self.truncated = truncated
        self.rows = []
        for i in range(1, parts + 1):
            pn = f"GB4-MEC-{i:04d}"
            self.rows.append(
                {"key": pn, "project": "GB4", "subassembly": "Pan base" if i % 2 else "Tilt", "kind": "part",
                 "description": f"Part {i}"}
            )
        self.fail: Exception | None = None
        self.detail_calls: list[str] = []
        self.version_calls: list[str] = []
        self.fetch_calls: list[str] = []
        self.invalidated = 0
        self._lock = threading.Lock()
        self.detail_cache: dict[str, PartDetails] = {}

    def health(self):
        return True

    def me(self):
        from pdm_viewer.repository.vault_api import Me

        return Me("dev@local", "Dev User", "engineer")

    def _check(self) -> None:
        if self.fail is not None:
            raise self.fail

    def list(self, folder_id):
        self._check()
        if not folder_id:
            return [FileEntry("GB4", "GB4", None, "folder")]
        return [FileEntry("GB4/Pan base", "Pan base", None, "folder"), FileEntry("GB4/Tilt", "Tilt", None, "folder")]

    def _entry(self, row) -> FileEntry:
        pn = row["key"]
        details = self.detail_cache.get(pn)
        info = VaultInfo(
            part_number=pn, project="GB4", subassembly=row["subassembly"], kind=row["kind"],
            description=row["description"], details_loaded=details is not None,
            locked_by=details.locked_by if details else None,
            latest_version=details.latest_version if details else None,
            step_sha256=details.latest_step_sha256 if details else None,
        )
        return FileEntry(pn, f"{pn}_part", None, "file", vault=info)

    def project_parts(self, code):
        self._check()
        return PartList([self._entry(r) for r in self.rows], self.truncated)

    def _number(self, pn: str) -> int:
        return int(pn[-4:])

    def details(self, pn, refresh=False):
        self._check()
        with self._lock:
            self.detail_calls.append(pn)
        n = self._number(pn)
        d = PartDetails(
            locked_by="dev@local" if n == 2 else None,
            locked_at=None,
            latest_version=None if n == 3 else 2,
            latest_step_sha256=None if n == 3 else _sha(n),
        )
        self.detail_cache[pn] = d
        return d

    def resolve_part(self, name):
        for row in self.rows:
            if row["key"] == name:
                return self._entry(row)
        return None

    def versions(self, pn, refresh=False):
        self._check()
        self.version_calls.append(pn)
        if self._number(pn) == 3:
            return []
        return [
            VersionInfo(12, 2, _sha(self._number(pn)), "second", "dev@local", "2026-12-04T23:00:34.123456"),
            VersionInfo(11, 1, _sha(100 + self._number(pn)), "first", "dev@local", "2026-12-03T10:00:00Z"),
        ]

    def fetch(self, file_id):
        self.fetch_calls.append(file_id)
        return FIXTURES / "box.step"

    def invalidate(self):
        self.invalidated += 1


@pytest.fixture
def ctx(tmp_path, qtbot):
    context = AppContext(Settings(cache_dir=str(tmp_path / "cache")), persist=False)
    yield context
    context.close_background()


def _panel(qtbot, ctx, repo, thumbs=None, size=(360, 700)) -> VaultBrowserPanel:
    panel = VaultBrowserPanel(ctx.run_in_background)
    qtbot.addWidget(panel)
    panel.resize(*size)
    panel.show()
    panel.set_repository(repo, thumbs)
    return panel


def _open_folder(qtbot, panel, folder="GB4/Pan base") -> None:
    qtbot.waitUntil(lambda: panel.tree_model.rowCount() == 1, timeout=5000)
    assert panel.select_folder(folder)


def test_tree_and_list_population(qtbot, ctx):
    repo = FakeRepo(parts=4)
    panel = _panel(qtbot, ctx, repo)
    _open_folder(qtbot, panel)
    project = panel.tree_model.item(0)
    assert [project.child(i).text() for i in range(project.rowCount())] == ["Pan base", "Tilt"]
    qtbot.waitUntil(lambda: panel.parts_model.rowCount() == 2, timeout=5000)
    assert [e.id for e in panel.part_rows()] == ["GB4-MEC-0001", "GB4-MEC-0003"]
    headers = [panel.parts_model.horizontalHeaderItem(c).text() for c in range(panel.parts_model.columnCount())]
    assert headers == ["Name", "Version", "Lock"]
    assert panel.parts_model.item(0, 0).text() == "Part 1"  # the key is only in the tooltip
    assert "GB4-MEC-0001" in panel.parts_model.item(0, 0).toolTip()
    # Selecting the project itself lists all of its parts.
    assert panel.select_folder("GB4")
    qtbot.waitUntil(lambda: panel.parts_model.rowCount() == 4, timeout=5000)


def test_details_for_visible_rows_fill_version_and_lock(qtbot, ctx):
    repo = FakeRepo(parts=6)
    panel = _panel(qtbot, ctx, repo)
    _open_folder(qtbot, panel, "GB4")
    qtbot.waitUntil(lambda: panel.parts_model.rowCount() == 6, timeout=5000)
    qtbot.waitUntil(lambda: panel.parts_model.item(1, 1).text() == "0002", timeout=5000)
    assert panel.parts_model.item(1, 2).text() == "\U0001f512"
    # Who has it locked: hover anywhere on the row.
    assert all(panel.parts_model.item(1, c).toolTip().startswith("Locked by dev@local") for c in range(3))
    assert panel.parts_model.item(0, 2).text() == "free"
    assert "Locked" not in panel.parts_model.item(0, 2).toolTip()
    qtbot.waitUntil(lambda: panel.parts_model.item(2, 1).text() == "no version", timeout=5000)


def test_part_list_fits_the_default_width_and_keeps_the_thumbnail_size(qtbot, ctx):
    repo = FakeRepo(parts=12)
    repo.rows[0]["description"] = "Pan motor adapter plate with cable relief and a very long name " * 3
    panel = _panel(qtbot, ctx, repo, size=(300, 700))
    _open_folder(qtbot, panel, "GB4")
    qtbot.waitUntil(lambda: panel.parts_model.rowCount() == 12, timeout=5000)
    qtbot.waitUntil(lambda: panel.parts_model.item(2, 1).text() == "no version", timeout=5000)
    view = panel.parts_view
    header = view.header()
    qtbot.waitUntil(lambda: header.length() == view.viewport().width(), timeout=5000)  # name takes the rest
    assert view.horizontalScrollBar().maximum() == 0
    side = panel.icon_logical_size()
    assert view.iconSize().width() == side
    heights = {view.visualRect(panel.parts_model.index(r, 0)).height() for r in range(3)}
    assert len(heights) == 1 and side <= heights.pop() <= side + 10  # the long name did not grow the rows


def test_details_are_loaded_only_for_visible_rows(qtbot, ctx):
    repo = FakeRepo(parts=40)
    panel = _panel(qtbot, ctx, repo, size=(360, 360))
    _open_folder(qtbot, panel, "GB4")
    qtbot.waitUntil(lambda: panel.parts_model.rowCount() == 40, timeout=5000)
    qtbot.waitUntil(lambda: len(repo.detail_calls) > 0, timeout=5000)
    qtbot.wait(200)
    assert 0 < len(repo.detail_calls) < 40
    first = len(repo.detail_calls)
    # Scrolling to the end loads the rows that came into view.
    bar = panel.parts_view.verticalScrollBar()
    bar.setValue(bar.maximum())
    qtbot.waitUntil(lambda: "GB4-MEC-0040" in repo.detail_calls, timeout=5000)
    assert len(repo.detail_calls) > first


def test_thumbnail_placeholder_then_image(qtbot, ctx, tmp_path):
    repo = FakeRepo(parts=2)
    service = ThumbnailService(ThumbnailCache(tmp_path / "thumbs"))
    try:
        panel = _panel(qtbot, ctx, repo, service)
        _open_folder(qtbot, panel, "GB4")
        qtbot.waitUntil(lambda: panel.parts_model.rowCount() == 2, timeout=5000)
        placeholder = panel._placeholder_icon.cacheKey()
        assert panel.parts_model.item(0, 0).icon().cacheKey() == placeholder
        qtbot.waitUntil(lambda: panel.parts_model.item(0, 0).icon().cacheKey() != placeholder, timeout=60000)
        assert "GB4-MEC-0001@2" in repo.fetch_calls  # explicit latest version, never the bare number
        assert service.cached(_sha(1)) is not None
    finally:
        service.shutdown(5000)


def test_no_thumbnail_requested_for_part_without_version(qtbot, ctx, tmp_path):
    repo = FakeRepo(parts=3)
    service = ThumbnailService(ThumbnailCache(tmp_path / "thumbs"))
    try:
        panel = _panel(qtbot, ctx, repo, service)
        _open_folder(qtbot, panel, "GB4")
        qtbot.waitUntil(lambda: panel.parts_model.rowCount() == 3, timeout=5000)
        qtbot.waitUntil(lambda: panel.parts_model.item(2, 1).text() == "no version", timeout=5000)
        qtbot.waitUntil(lambda: len(repo.fetch_calls) == 2 and service.is_idle(), timeout=60000)
        assert all(not c.startswith("GB4-MEC-0003") for c in repo.fetch_calls)
    finally:
        service.shutdown(5000)


def test_banner_on_error_and_retry(qtbot, ctx):
    repo = FakeRepo()
    repo.fail = Unreachable()
    panel = _panel(qtbot, ctx, repo)
    qtbot.waitUntil(lambda: panel.error_text() == "Server unreachable", timeout=5000)
    assert panel.retry_button.isVisible()
    assert panel.tree_model.rowCount() == 0  # the panel stays usable (no crash, just empty)
    repo.fail = None
    with qtbot.waitSignal(panel.retry_requested, timeout=2000):
        panel.retry_button.click()
    qtbot.waitUntil(lambda: panel.tree_model.rowCount() == 1, timeout=5000)
    assert panel.error_text() == ""
    assert repo.invalidated == 1


def test_banner_shows_not_connected_text(qtbot, ctx):
    repo = FakeRepo()
    repo.fail = NotConnected()
    panel = _panel(qtbot, ctx, repo)
    qtbot.waitUntil(lambda: panel.error_text() == "Not connected through Tailscale", timeout=5000)


def test_truncated_warning(qtbot, ctx):
    repo = FakeRepo(parts=3, truncated=True)
    panel = _panel(qtbot, ctx, repo)
    _open_folder(qtbot, panel)
    qtbot.waitUntil(lambda: panel.truncated_label.isVisible(), timeout=5000)
    assert panel.truncated_label.text() == TRUNCATED_TEXT
    repo.truncated = False
    panel.refresh()
    qtbot.waitUntil(lambda: panel.tree_model.rowCount() == 1, timeout=5000)
    assert panel.select_folder("GB4/Pan base")
    qtbot.waitUntil(lambda: panel.parts_model.rowCount() == 2, timeout=5000)
    assert not panel.truncated_label.isVisible()


def test_details_window_lists_versions_and_opens_one(qtbot, ctx):
    repo = FakeRepo(parts=2)
    panel = _panel(qtbot, ctx, repo)
    _open_folder(qtbot, panel)
    qtbot.waitUntil(lambda: panel.parts_model.rowCount() == 1, timeout=5000)
    qtbot.waitUntil(lambda: panel.parts_model.item(0, 1).text() == "0002", timeout=5000)
    panel.parts_view.setCurrentIndex(panel.parts_model.index(0, 0))
    assert not hasattr(panel, "versions_view") and panel.splitter.count() == 2  # no version list in the panel
    wanted: list[FileEntry] = []
    panel.details_requested.connect(wanted.append)
    panel.details_action.trigger()
    dialog = PartDetailsDialog(wanted[0], repo, ctx.run_in_background)
    qtbot.addWidget(dialog)
    qtbot.waitUntil(lambda: dialog.versions_model.rowCount() == 2, timeout=5000)
    assert dialog.values["Name"].text() == "Part 1" and dialog.values["ID"].text() == "0001"
    assert dialog.values["Latest version"].text() == "0002" and dialog.values["Locked by"].text() == "nobody"
    assert dialog.versions_model.item(0, 0).text() == "0002 (latest)" and dialog.versions_model.item(1, 0).text() == "0001"
    assert dialog.versions_model.item(0, 2).text() == "dev@local"
    assert dialog.versions_model.item(0, 3).text() == "second"
    assert len(dialog.versions_model.item(0, 1).text()) == len("2026-12-05 00:00")  # local time, minutes
    activated: list[FileEntry] = []
    dialog.open_requested.connect(activated.append)
    dialog.versions_view.doubleClicked.emit(dialog.versions_model.index(1, 0))
    assert len(activated) == 1
    entry = activated[0]
    assert entry.id == "GB4-MEC-0001@1" and entry.vault.version == 1 and entry.vault.latest_version == 2
    assert entry.vault.step_sha256 == _sha(101)
    edited: list[FileEntry] = []
    dialog.edit_requested.connect(edited.append)
    dialog.edit_button.click()  # no version row selected: the part itself
    assert edited[0].id == "GB4-MEC-0001" and edited[0].vault.version is None


def test_part_signals(qtbot, ctx):
    repo = FakeRepo(parts=2)
    panel = _panel(qtbot, ctx, repo)
    selected: list = []
    clicked: list = []
    activated: list = []
    panel.file_selected.connect(selected.append)
    panel.file_clicked.connect(clicked.append)
    panel.file_activated.connect(activated.append)
    _open_folder(qtbot, panel)
    qtbot.waitUntil(lambda: panel.parts_model.rowCount() == 1, timeout=5000)
    index = panel.parts_model.index(0, 0)
    panel.parts_view.setCurrentIndex(index)
    assert selected and selected[-1].id == "GB4-MEC-0001" and selected[-1].vault is not None
    assert panel.current_entry().id == "GB4-MEC-0001"
    panel.parts_view.clicked.emit(index)
    assert [e.id for e in clicked] == ["GB4-MEC-0001"]
    panel.parts_view.doubleClicked.emit(index)
    assert [e.id for e in activated] == ["GB4-MEC-0001"]  # latest: the bare number
    assert panel.select_entry("GB4-MEC-0001@2")


def test_icons_scale_with_device_pixel_ratio(qtbot, ctx, monkeypatch):
    monkeypatch.setattr(VaultBrowserPanel, "devicePixelRatioF", lambda self: 2.0)
    panel = _panel(qtbot, ctx, None)
    assert panel.icon_pixel_size() == panel.icon_logical_size() * 2
    pm = panel.placeholder_pixmap()
    assert pm.devicePixelRatio() == 2.0 and pm.width() == panel.icon_pixel_size()
    assert panel.parts_view.iconSize().width() == panel.icon_logical_size()


def test_stale_answers_after_repository_change_are_dropped(qtbot, ctx):
    repo = FakeRepo()
    panel = _panel(qtbot, ctx, repo)
    panel.set_repository(None)  # before the answer arrives
    qtbot.wait(300)
    assert panel.tree_model.rowCount() == 0 and panel.error_text() == ""


def test_main_window_swaps_in_the_vault_panel(qtbot, tmp_path, monkeypatch):
    from pdm_viewer.ui.main_window import MainWindow

    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: 0)
    repo = FakeRepo()
    context = AppContext(
        Settings(cache_dir=str(tmp_path / "cache"), repository_source="server", server_url="http://fake:1"),
        persist=False,
        api_repository_factory=lambda url, vault, proposed: repo,
    )
    win = MainWindow(settings=QSettings(str(tmp_path / "qt.ini"), QSettings.Format.IniFormat), context=context)
    qtbot.addWidget(win)
    win.show()
    assert win.files_dock.windowTitle() == "Vault" and win.files_dock.widget() is win.vault_browser
    assert win.browser is win.vault_browser
    qtbot.waitUntil(lambda: win.vault_browser.tree_model.rowCount() == 1, timeout=5000)
    # Back to a local folder: Files panel, title, no connection label.
    win.apply_settings(Settings(**{**context.settings.__dict__, "repository_source": "folder",
                                   "repository_root": str(FIXTURES)}))
    assert win.files_dock.windowTitle() == "Files" and win.files_dock.widget() is win.file_browser
    assert not win.connection_label.isVisible()
    win.close()


def test_failed_thumbnail_is_not_requested_again(qtbot, ctx, tmp_path):
    repo = FakeRepo(parts=2)

    def no_step(file_id):
        repo.fetch_calls.append(file_id)
        raise Unreachable()

    repo.fetch = no_step
    service = ThumbnailService(ThumbnailCache(tmp_path / "thumbs"))
    try:
        panel = _panel(qtbot, ctx, repo, service)
        _open_folder(qtbot, panel, "GB4")
        qtbot.waitUntil(lambda: panel.parts_model.rowCount() == 2, timeout=5000)
        qtbot.waitUntil(lambda: len(repo.fetch_calls) == 2 and service.is_idle(), timeout=10000)
        qtbot.waitUntil(lambda: len(panel._thumb_failed) == 2, timeout=5000)
        assert "No preview" in panel.parts_model.item(0, 0).toolTip()
        for _ in range(3):  # scrolling / resizing re-runs the visible-row pass
            panel._schedule_visible()
            qtbot.wait(100)
        panel._load_visible()
        qtbot.wait(200)
        assert len(repo.fetch_calls) == 2
    finally:
        service.shutdown(5000)


def test_404_for_one_part_marks_only_that_row(qtbot, ctx):
    from pdm_viewer.repository.vault_api import NotFoundOnServer

    repo = FakeRepo(parts=6)
    real = repo.details

    def details(pn, refresh=False):
        if pn == "GB4-MEC-0002":
            raise NotFoundOnServer(pn)
        return real(pn, refresh)

    repo.details = details
    panel = _panel(qtbot, ctx, repo)
    _open_folder(qtbot, panel, "GB4")
    qtbot.waitUntil(lambda: panel.parts_model.rowCount() == 6, timeout=5000)
    qtbot.waitUntil(lambda: panel.parts_model.item(1, 1).text() == "?", timeout=5000)
    assert "Not found on the server: GB4-MEC-0002" in panel.parts_model.item(1, 0).toolTip()
    qtbot.waitUntil(lambda: panel.parts_model.item(0, 1).text() == "0002", timeout=5000)
    assert panel.error_text() == ""
    assert all(panel.parts_model.item(r, 1).text() != "…" for r in range(6))


def test_connection_class_error_for_details_uses_the_banner(qtbot, ctx):
    repo = FakeRepo(parts=2)

    def details(pn, refresh=False):
        raise NotConnected()

    repo.details = details
    panel = _panel(qtbot, ctx, repo)
    _open_folder(qtbot, panel, "GB4")
    qtbot.waitUntil(lambda: panel.error_text() == "Not connected through Tailscale", timeout=5000)
