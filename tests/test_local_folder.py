"""LocalFolderRepository against tests/fixtures and temporary trees."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

import pytest

from pdm_viewer.model.entry import FileEntry
from pdm_viewer.repository import LocalFolderRepository, Repository


@pytest.fixture
def repo(fixtures_dir: Path) -> LocalFolderRepository:
    return LocalFolderRepository(fixtures_dir)


def test_implements_protocol(repo):
    assert isinstance(repo, Repository)
    assert repo.root == Path(repo.root).resolve()


def test_list_root_folders_first_and_filters(repo, fixtures_dir):
    entries = repo.list(None)
    assert [(e.kind, e.id, e.name) for e in entries] == [
        ("folder", "parts", "parts"),
        ("file", "asm_demo.step", "asm_demo"),
        ("file", "box.step", "box"),
    ]
    assert all(e.id != "make_fixtures.py" for e in entries)
    assert repo.list("") == entries
    box = entries[2]
    assert box.path == (fixtures_dir / "box.step").resolve()
    assert box.size == (fixtures_dir / "box.step").stat().st_size
    assert box.modified == pytest.approx((fixtures_dir / "box.step").stat().st_mtime)
    assert entries[0].size is None


def test_list_subfolder(repo):
    entries = repo.list("parts")
    assert [e.id for e in entries] == [
        "parts/GB4-PRT-0001.step",
        "parts/GB4-PRT-0002.step",
        "parts/GB4-PRT-0003.step",
    ]
    assert [e.name for e in entries] == ["GB4-PRT-0001", "GB4-PRT-0002", "GB4-PRT-0003"]
    assert all(isinstance(e, FileEntry) and e.kind == "file" for e in entries)


def test_list_sorting_case_insensitive_and_stp(tmp_path):
    (tmp_path / "b.STP").write_text("x")
    (tmp_path / "A.step").write_text("x")
    (tmp_path / "c.Step").write_text("x")
    (tmp_path / "notes.txt").write_text("x")
    (tmp_path / "zeta").mkdir()
    (tmp_path / "Alpha").mkdir()
    entries = LocalFolderRepository(tmp_path).list(None)
    assert [e.id for e in entries] == ["Alpha", "zeta", "A.step", "b.STP", "c.Step"]


def test_fetch_returns_absolute_path(repo, fixtures_dir):
    path = repo.fetch("parts/GB4-PRT-0002.step")
    assert path.is_absolute()
    assert path == (fixtures_dir / "parts" / "GB4-PRT-0002.step").resolve()


def test_unknown_ids_raise(repo):
    with pytest.raises(FileNotFoundError):
        repo.fetch("parts/nope.step")
    with pytest.raises(FileNotFoundError):
        repo.list("nope")
    with pytest.raises(FileNotFoundError):
        repo.fetch("parts")  # a folder is not a file
    assert not repo.exists("nope")
    assert repo.exists("parts") and repo.exists("box.step")


@pytest.mark.parametrize("bad", ["../x", "parts/../../x", "/etc/passwd", "C:/Windows", ".."])
def test_escaping_ids_raise_value_error(repo, bad):
    with pytest.raises(ValueError):
        repo.fetch(bad)
    with pytest.raises(ValueError):
        repo.list(bad)
    assert not repo.exists(bad)


def test_resolve_part_exact(repo):
    entry = repo.resolve_part("GB4-PRT-0002")
    assert entry is not None and entry.id == "parts/GB4-PRT-0002.step"
    assert entry.kind == "file" and entry.name == "GB4-PRT-0002"


def test_resolve_part_instance_suffixes(repo):
    assert repo.resolve_part("GB4-PRT-0002-2").id == "parts/GB4-PRT-0002.step"
    assert repo.resolve_part("GB4-PRT-0001-1").id == "parts/GB4-PRT-0001.step"
    assert repo.resolve_part("GB4-PRT-0003_1").id == "parts/GB4-PRT-0003.step"
    assert repo.resolve_part("GB4-PRT-0003:4").id == "parts/GB4-PRT-0003.step"


def test_resolve_part_case_insensitive(repo):
    assert repo.resolve_part("gb4-prt-0003").id == "parts/GB4-PRT-0003.step"
    assert repo.resolve_part("BOX").id == "box.step"


def test_resolve_part_unknown(repo):
    assert repo.resolve_part("GB4-PRT-9999") is None
    assert repo.resolve_part("GB4-SUB-0001-1") is None
    assert repo.resolve_part("") is None


def test_invalidate_picks_up_new_files(tmp_path, fixtures_dir):
    root = tmp_path / "copy"
    shutil.copytree(fixtures_dir, root)
    repo = LocalFolderRepository(root)
    assert repo.resolve_part("GB4-PRT-0004") is None
    shutil.copy(root / "parts" / "GB4-PRT-0001.step", root / "parts" / "GB4-PRT-0004.step")
    assert repo.resolve_part("GB4-PRT-0004") is None  # cached index
    repo.invalidate()
    assert repo.resolve_part("GB4-PRT-0004-1").id == "parts/GB4-PRT-0004.step"


def test_ambiguous_prefers_shallowest(tmp_path, caplog):
    (tmp_path / "a" / "deep").mkdir(parents=True)
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "deep" / "P-1.step").write_text("x")
    (tmp_path / "b" / "p-1.STEP").write_text("x")
    repo = LocalFolderRepository(tmp_path)
    with caplog.at_level(logging.WARNING, logger="pdm_viewer.repository.local_folder"):
        entry = repo.resolve_part("P-1")
    assert entry is not None and entry.id == "b/p-1.STEP"
    assert any("Ambiguous" in r.getMessage() for r in caplog.records)

    (tmp_path / "P-1.stp").write_text("x")
    repo.invalidate()
    assert repo.resolve_part("p-1").id == "P-1.stp"


def test_symlink_escaping_root_is_hidden(tmp_path):
    import os

    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "linked.step"
    target.write_text("x")
    root = tmp_path / "root"
    (root / "A").mkdir(parents=True)
    (root / "A" / "inside.step").write_text("x")
    link = root / "A" / "linked.step"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation not permitted: {exc}")
    repo = LocalFolderRepository(root)
    assert [e.id for e in repo.list("A")] == ["A/inside.step"]
    assert repo.resolve_part("linked") is None
    assert repo.resolve_part("inside").id == "A/inside.step"
    for entry in repo.list("A"):
        repo.fetch(entry.id)  # everything listed is fetchable


def test_missing_root_error_names_root(tmp_path):
    root = tmp_path / "gone"
    root.mkdir()
    repo = LocalFolderRepository(root)
    root.rmdir()
    with pytest.raises(FileNotFoundError) as info:
        repo.list(None)
    assert "None" not in str(info.value)
    assert "(root)" in str(info.value)
