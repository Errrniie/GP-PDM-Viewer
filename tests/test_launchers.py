"""SolidWorksEditor and BambuStudioPrinter with a fake launcher."""

from __future__ import annotations

from pathlib import Path

import pytest

from pdm_viewer.cad_editor import CadEditor, EditorNotConfigured, SolidWorksEditor
from pdm_viewer.model.entry import FileEntry
from pdm_viewer.printing import BambuStudioPrinter, PrintService, PrinterNotConfigured


class FakeLauncher:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> None:
        self.calls.append(list(argv))


@pytest.fixture
def exe(tmp_path: Path) -> Path:
    path = tmp_path / "tool.exe"
    path.write_bytes(b"")
    return path


@pytest.fixture
def entry(fixtures_dir: Path) -> FileEntry:
    path = fixtures_dir / "box.step"
    return FileEntry(id="box.step", name="box", path=path, kind="file")


ADAPTERS = [
    (SolidWorksEditor, "open", EditorNotConfigured, CadEditor),
    (BambuStudioPrinter, "send", PrinterNotConfigured, PrintService),
]


@pytest.mark.parametrize("cls,method,not_configured,protocol", ADAPTERS)
def test_launches_exe_with_file(cls, method, not_configured, protocol, exe, entry):
    fake = FakeLauncher()
    adapter = cls(exe, launcher=fake)
    assert isinstance(adapter, protocol)
    assert adapter.is_configured()
    getattr(adapter, method)(entry)
    assert fake.calls == [[str(exe), str(entry.path)]]


@pytest.mark.parametrize("cls,method,not_configured,protocol", ADAPTERS)
@pytest.mark.parametrize("exe_value", ["", "C:/definitely/missing/tool.exe"])
def test_missing_exe(cls, method, not_configured, protocol, exe_value, entry):
    fake = FakeLauncher()
    adapter = cls(exe_value, launcher=fake)
    assert not adapter.is_configured()
    with pytest.raises(not_configured) as info:
        getattr(adapter, method)(entry)
    assert isinstance(info.value, RuntimeError)
    assert "Settings" in str(info.value)
    assert fake.calls == []


@pytest.mark.parametrize("cls,method,not_configured,protocol", ADAPTERS)
def test_missing_file(cls, method, not_configured, protocol, exe, tmp_path):
    fake = FakeLauncher()
    adapter = cls(exe, launcher=fake)
    missing = FileEntry(id="x.step", name="x", path=tmp_path / "x.step", kind="file")
    with pytest.raises(FileNotFoundError):
        getattr(adapter, method)(missing)
    no_path = FileEntry(id="y.step", name="y", path=None, kind="file")
    with pytest.raises(FileNotFoundError):
        getattr(adapter, method)(no_path)
    assert fake.calls == []


@pytest.mark.parametrize("cls,method,not_configured,protocol", ADAPTERS)
def test_missing_file_checked_before_exe(cls, method, not_configured, protocol, tmp_path):
    adapter = cls("", launcher=FakeLauncher())
    missing = FileEntry(id="x.step", name="x", path=tmp_path / "x.step", kind="file")
    with pytest.raises(FileNotFoundError):
        getattr(adapter, method)(missing)
