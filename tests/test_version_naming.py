"""Version naming (docs/VERSION-NAMING.md): 4-digit versions in the UI texts, serial keys on the pipes."""

from __future__ import annotations

from pdm_viewer.link import protocol
from pdm_viewer.link.addin import AddinLink
from pdm_viewer.model.entry import FileEntry, VaultInfo
from pdm_viewer.repository.vault_api import WhereUsed, format_version
from pdm_viewer.ui.part_details import version_row_text
from pdm_viewer.ui.vault_browser import lock_text, version_text

KEY = "GB4-MEC-0001"


def entry(**kwargs) -> FileEntry:
    return FileEntry(KEY, KEY, None, "file", vault=VaultInfo(KEY, **kwargs))


def test_version_column_shows_four_digits_never_v():
    assert version_text(entry(details_loaded=True, latest_version=3)) == "0003"
    assert version_text(entry(details_loaded=True, latest_version=12)) == "0012"
    assert version_text(entry(details_loaded=True, latest_version=None)) == "no version"
    assert version_text(entry(details_loaded=False)) == "…"
    assert lock_text(entry(details_loaded=True)) == "free"


def test_version_rows_newest_first_with_the_latest_marked():
    latest = 3
    rows = [version_row_text(n, latest) for n in (3, 2, 1)]
    assert rows == ["0003 (latest)", "0002", "0001"]
    assert version_row_text(1, None) == "0001"  # latest unknown: nothing marked
    assert format_version(0) == "0000" and format_version(9999) == "9999"


def test_where_used_text_says_which_version_is_used():
    row = WhereUsed("GB4-ASM-0001", assembly_version=5, child_version=2, quantity=4)
    assert row.text() == "GB4-ASM-0001 (version 0005) uses version 0002, quantity 4"


def test_open_request_carries_the_key_in_part_number_and_an_int_version():
    sent: list[dict] = []
    link = AddinLink("GoosePdm.Addin.never", send=lambda pipe, req, **kw: sent.append(req) or {"ok": True},
                     allow_foreground=lambda: None)
    link.open(KEY)
    link.open(KEY, 2)
    assert sent[0]["type"] == "open" and sent[0]["part_number"] == KEY and "version" not in sent[0]
    assert sent[1]["part_number"] == KEY and sent[1]["version"] == 2 and isinstance(sent[1]["version"], int)


def test_select_request_from_the_command_line_keeps_the_key_case():
    from pdm_viewer import main as app_main

    args = app_main._parse_args(["--part", KEY, "--version", "4"])
    request = app_main.link_request(args)
    assert request["type"] == "select" and request["part_number"] == KEY and request["version"] == 4
