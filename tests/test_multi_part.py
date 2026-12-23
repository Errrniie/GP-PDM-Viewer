"""Edit / Print with several parts selected (fake launchers, fake add-in, fake SolidWorks only)."""

from __future__ import annotations

from pathlib import Path

import pytest

from pdm_viewer.cad_editor.solidworks import SolidWorksEditor, SolidWorksNotRunning
from pdm_viewer.link.addin import (
    AddinLink,
    AddinWaitCancelled,
    open_many_in_solidworks,
)
from pdm_viewer.link.client import PipeTimeout
from pdm_viewer.model.entry import FileEntry
from pdm_viewer.printing import BambuStudioPrinter
from tests.test_edit_print_wiring import FIXTURES, FakeSw, Rig, _vault_window, rig  # noqa: F401 (fixture)

BUSY = "SolidWorks is busy with another Get Latest. Try again when it finishes."


@pytest.fixture
def asm(rig, qtbot):  # noqa: F811
    """A folder-mode window with asm_demo.step open; ``asm(**window options)``."""

    def make(**options):
        win, launches, context = rig.window(**{"reuse": False, **options})
        with qtbot.waitSignal(win.model_loaded, timeout=30000):
            win.open_file(FIXTURES / "asm_demo.step")
        return win, launches, context

    return make


def select_rows(win, *node_ids: str) -> None:
    """Select tree rows like a user's Ctrl+clicks."""
    sm = win.tree_panel.tree.selectionModel()
    flags = sm.SelectionFlag
    for i, node_id in enumerate(node_ids):
        how = flags.ClearAndSelect if i == 0 else flags.Select
        sm.select(win.tree_panel.index_for(node_id), how | flags.Rows)


def file_names(argv: list[str]) -> list[str]:
    return [Path(a).name for a in argv[1:]]


# ------------------------------------------------------------------ Print
def test_print_sends_every_selected_part_in_one_launch(rig, asm):  # noqa: F811
    win, launches, _ = asm()
    assert win.browser.current_entry() is not None  # box.step is selected in Files, but earlier
    select_rows(win, "0/0", "0/1")
    win.print_action.trigger()
    assert len(launches) == 1 and launches[0][0] == str(rig.bambu_exe)
    assert file_names(launches[0]) == ["GB4-PRT-0001.step", "GB4-PRT-0002.step"]
    assert win.status_label.text() == "Opened 2 files in Bambu Studio"
    assert "2 selected files" in win.print_action.toolTip()


def test_parts_picked_in_the_3d_view_count_too(asm):
    win, launches, _ = asm()
    win.viewport.select(["0/0"])
    win.viewport.select(["0/3/0"], exclusive=False)
    win.print_action.trigger()
    assert file_names(launches[0]) == ["GB4-PRT-0001.step", "GB4-PRT-0003.step"]


def test_the_same_part_twice_is_one_file(asm):
    win, launches, _ = asm()
    select_rows(win, "0/1", "0/2")
    win.print_action.trigger()
    assert len(launches) == 1 and file_names(launches[0]) == ["GB4-PRT-0002.step"]


def test_file_selected_after_the_parts_wins(asm):
    win, launches, _ = asm()
    select_rows(win, "0/0", "0/1")
    win.browser.select_entry("asm_demo.step")
    win.browser.select_entry("box.step")
    win.print_action.trigger()
    assert file_names(launches[0]) == ["box.step"]


def test_top_row_is_the_open_file(asm):
    win, launches, _ = asm()
    select_rows(win, "0")
    win.print_action.trigger()
    assert file_names(launches[0]) == ["asm_demo.step"]
    select_rows(win, "0", "0/0")  # the part is inside the assembly already selected
    win.print_action.trigger()
    assert file_names(launches[1]) == ["asm_demo.step"]


def test_selection_hidden_by_the_filter_still_counts(asm):
    win, launches, _ = asm()
    win.tree_panel.set_filter("0001")
    win.viewport.select(["0/0", "0/3/0"])
    win.print_action.trigger()
    assert file_names(launches[0]) == ["GB4-PRT-0001.step", "GB4-PRT-0003.step"]


def test_part_without_a_file_is_named_and_the_rest_opens(asm, monkeypatch):
    win, launches, _ = asm()
    infos: list[str] = []
    monkeypatch.setattr(win, "_show_info", lambda title, text: infos.append(text))
    win._resolved["0/3/0"] = None
    select_rows(win, "0/0", "0/1", "0/3/0")
    win.print_action.trigger()
    assert file_names(launches[0]) == ["GB4-PRT-0001.step", "GB4-PRT-0002.step"]
    assert win.status_label.text() == "Opened 2 files in Bambu Studio; 1 not opened"
    assert len(infos) == 1 and "GB4-PRT-0003" in infos[0]
    for node_id in ("0/0", "0/1"):
        win._resolved[node_id] = None
    win.print_action.trigger()  # nothing at all: never falls back to the file selected in Files
    assert len(launches) == 1 and len(infos) == 2


def test_print_vault_parts_downloads_all_then_launches_once(rig, qtbot):  # noqa: F811
    win, launches, repo = _vault_window(rig, qtbot)
    entries = [repo.resolve_part("GB4-MEC-0001"), repo.resolve_part("GB4-MEC-0002")]
    win._print_many(entries, [])
    rig.wait_status(win, "Opened 2 files in Bambu Studio")
    assert len(launches) == 1 and len(launches[0]) == 3
    assert {"GB4-MEC-0001", "GB4-MEC-0002"} <= set(repo.fetch_calls)


def test_print_vault_parts_one_without_step(rig, qtbot):  # noqa: F811
    win, launches, repo = _vault_window(rig, qtbot)
    fetch = repo.fetch

    def one_fails(file_id):
        if file_id == "GB4-MEC-0002":
            raise OSError("no STEP")
        return fetch(file_id)

    repo.fetch = one_fails
    win._print_many([repo.resolve_part("GB4-MEC-0001"), repo.resolve_part("GB4-MEC-0002")], [])
    rig.wait_status(win, "Opened 1 file in Bambu Studio; 1 not opened")
    assert len(launches) == 1 and len(launches[0]) == 2


def test_printer_checks_every_file_before_launching(tmp_path):
    exe = tmp_path / "bambu-studio.exe"
    exe.write_bytes(b"")
    launches: list[list[str]] = []
    good = FileEntry("a", "a", FIXTURES / "box.step", "file")
    with pytest.raises(FileNotFoundError):
        BambuStudioPrinter(exe, launches.append).send_many([good, FileEntry("b", "b", tmp_path / "no.step", "file")])
    assert launches == []


# ------------------------------------------------------------------ Edit
def test_edit_sends_every_selected_vault_part_to_the_addin(rig, qtbot, asm):  # noqa: F811
    """Busy refusals are waited out: the add-in takes one part at a time."""
    win, launches, context = asm()
    sent: list[str] = []
    refusals = [BUSY, BUSY]

    def send(_pipe, request, **_kw):
        if sent and refusals:
            return {"ok": False, "error": refusals.pop()}
        sent.append(request["part_number"])
        return {"ok": True}

    context._addin_link = AddinLink("GoosePdm.Addin.never", send=send, allow_foreground=lambda: None)
    context._link_options = {"pipe_probe": lambda name: True, "poll_interval": 0.01}
    for i, node_id in enumerate(("0/0", "0/1", "0/3/0"), start=1):
        name = f"GB4-MEC-{i:04d}_Part"  # a part file name on disk: Edit goes through the add-in
        win._resolved[node_id] = FileEntry(name, name, rig.tmp / f"{name}.step", "file")
    select_rows(win, "0/0", "0/1", "0/3/0")
    win.edit_action.trigger()
    rig.wait_status(win, "Opened 3 files in SolidWorks")
    assert sent == ["GB4-MEC-0001", "GB4-MEC-0002", "GB4-MEC-0003"]
    assert launches == [] and refusals == [] and not win._link_busy


def test_edit_local_files_go_into_the_running_solidworks(rig, asm):  # noqa: F811
    sw = FakeSw()
    win, launches, _ = asm(reuse=True, pids=(111,), sw=sw)
    select_rows(win, "0/0", "0/1", "0/3/0")
    win.edit_action.trigger()
    rig.wait_status(win, "Opened 3 files in SolidWorks")
    assert [Path(p).name for p in sw.loaded] == ["GB4-PRT-0001.step", "GB4-PRT-0002.step", "GB4-PRT-0003.step"]
    assert launches == []


@pytest.mark.parametrize("reuse", [True, False])
def test_open_many_starts_solidworks_only_once(tmp_path, reuse):
    exe = tmp_path / "SLDWORKS.exe"
    exe.write_bytes(b"")
    sw, launches, sleeps = FakeSw(), [], []

    def connect():
        if len(sleeps) < 3:  # still starting
            raise SolidWorksNotRunning("starting")
        return sw

    editor = SolidWorksEditor(
        exe, launches.append, reuse_running=reuse, com_connector=connect,
        process_probe=lambda name: [1] if launches else [], bring_to_front=lambda hwnd: True,
    )
    entries = [FileEntry(n, n, FIXTURES / "parts" / f"{n}.step", "file") for n in ("GB4-PRT-0001", "GB4-PRT-0002", "GB4-PRT-0003")]
    outcome = editor.open_many(entries, sleep=sleeps.append)
    assert [error for _, _, error in outcome] == [None, None, None]
    assert len(launches) == 1 and launches[0][1].endswith("GB4-PRT-0001.step")
    assert [Path(p).name for p in sw.loaded] == ["GB4-PRT-0002.step", "GB4-PRT-0003.step"]


def _many(replies, parts, **options):
    sent: list[str] = []

    def send(_pipe, request, **_kw):
        sent.append(request["part_number"])
        reply = replies.pop(0) if replies else {"ok": True}
        if isinstance(reply, Exception):
            raise reply
        return reply

    link = AddinLink("GoosePdm.Addin.never", send=send, allow_foreground=lambda: None)
    result = open_many_in_solidworks(
        parts, solidworks_exe="", link=link, pipe_probe=lambda name: True, sleep=lambda s: None, **options
    )
    return result, sent


def test_open_many_refused_part_does_not_stop_the_others():
    replies = [{"ok": False, "error": "Not in the vault"}, PipeTimeout("slow"), {"ok": True}]
    result, sent = _many(replies, [("GB4-MEC-0001", None), ("GB4-MEC-0002", None)])
    assert sent == ["GB4-MEC-0001", "GB4-MEC-0002", "GB4-MEC-0002"]  # no reply: asked again
    assert result.opened == ["GB4-MEC-0002"] and result.failed == [("GB4-MEC-0001", "Not in the vault")]


def test_open_many_busy_gives_up_at_the_deadline():
    result, sent = _many([{"ok": False, "error": BUSY}], [("GB4-MEC-0001", None)], busy_seconds=0)
    assert result.opened == [] and result.failed == [("GB4-MEC-0001", BUSY)] and len(sent) == 1


def test_open_many_cancel():
    with pytest.raises(AddinWaitCancelled):
        _many([], [("GB4-MEC-0001", None)], cancelled=lambda: True)
