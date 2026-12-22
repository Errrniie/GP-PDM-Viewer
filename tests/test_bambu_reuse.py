"""BambuStudioPrinter running-instance handling (plan v2 item 5). Fully faked; temp config files only."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from pdm_viewer.model.entry import FileEntry
from pdm_viewer.printing import (
    BambuStudioPrinter,
    PrinterNotConfigured,
    SendResult,
    bambu_config_path,
    read_single_instance,
)
from pdm_viewer.printing.bambu_studio import SINGLE_INSTANCE_HINT


class FakeLauncher:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> None:
        self.calls.append(list(argv))


@pytest.fixture
def exe(tmp_path: Path) -> Path:
    p = tmp_path / "bambu-studio.exe"
    p.write_bytes(b"")
    return p


@pytest.fixture
def entry(fixtures_dir: Path) -> FileEntry:
    return FileEntry(id="box.step", name="box", path=fixtures_dir / "box.step", kind="file")


def write_conf(path: Path, single, *, trailer=True) -> Path:
    body = json.dumps({"app": {"single_instance": single, "other": "x"}}, indent=4)
    path.write_text(body + ("\n# MD5 checksum 0123456789abcdef\n" if trailer else ""), encoding="utf-8")
    return path


def make(exe, tmp_path, *, pids=(9,), single=True, detect=True, dismissed=False, activate=None):
    launcher = FakeLauncher()
    activations: list = []

    def default_activate(p):
        activations.append(list(p))
        return True

    conf = write_conf(tmp_path / "BambuStudio.conf", single)
    printer = BambuStudioPrinter(
        exe, launcher, detect_running=detect, process_probe=lambda n: list(pids), config_path=conf,
        activate_window=activate or default_activate, hint_dismissed=dismissed,
    )
    return printer, launcher, activations


def test_running_single_instance_on_reuses_and_activates(exe, tmp_path, entry):
    printer, launcher, acts = make(exe, tmp_path, single=True)
    result = printer.send(entry)
    assert result == SendResult(reused=True, brought_to_front=True, show_single_instance_hint=False)
    assert acts == [[9]]
    assert launcher.calls == [[str(exe), str(entry.path)]]


def test_running_single_instance_on_activation_fails(exe, tmp_path, entry):
    printer, launcher, _ = make(exe, tmp_path, activate=lambda p: False)
    assert printer.send(entry) == SendResult(reused=True, brought_to_front=False)
    assert len(launcher.calls) == 1


def test_activation_raising_is_swallowed(exe, tmp_path, entry):
    def boom(p):
        raise RuntimeError("x")

    printer, launcher, _ = make(exe, tmp_path, activate=boom)
    assert printer.send(entry) == SendResult(reused=True, brought_to_front=False)
    assert len(launcher.calls) == 1


def test_running_single_instance_off_shows_hint(exe, tmp_path, entry):
    printer, launcher, acts = make(exe, tmp_path, single=False)
    result = printer.send(entry)
    assert result == SendResult(reused=False, brought_to_front=False, show_single_instance_hint=True)
    assert acts == []
    assert len(launcher.calls) == 1


def test_running_single_instance_off_dismissed_no_hint(exe, tmp_path, entry):
    printer, launcher, _ = make(exe, tmp_path, single=False, dismissed=True)
    assert printer.send(entry) == SendResult()
    assert len(launcher.calls) == 1


def test_not_running_plain_launch(exe, tmp_path, entry):
    printer, launcher, acts = make(exe, tmp_path, pids=(), single=True)
    assert printer.send(entry) == SendResult()
    assert acts == []
    assert launcher.calls == [[str(exe), str(entry.path)]]


def test_detect_off_never_probes(exe, tmp_path, entry):
    probed = []
    printer = BambuStudioPrinter(exe, FakeLauncher(), detect_running=False,
                                 process_probe=lambda n: probed.append(n) or [1])
    assert printer.send(entry) == SendResult()
    assert probed == []


def test_probe_raising_means_not_running(exe, tmp_path, entry):
    def probe(n):
        raise OSError("x")

    launcher = FakeLauncher()
    printer = BambuStudioPrinter(exe, launcher, detect_running=True, process_probe=probe)
    assert printer.send(entry) == SendResult()
    assert len(launcher.calls) == 1


def test_never_passes_single_instance_flag(exe, tmp_path, entry):
    for single in (True, False):
        for pids in ((9,), ()):
            printer, launcher, _ = make(exe, tmp_path, single=single, pids=pids)
            printer.send(entry)
            assert all(not a.startswith("--") for c in launcher.calls for a in c)
            assert all(len(c) == 2 for c in launcher.calls)
            assert launcher.calls[0] == [str(exe), str(entry.path)]


def test_missing_file_and_unconfigured(exe, tmp_path, entry):
    launcher = FakeLauncher()
    printer = BambuStudioPrinter(exe, launcher, detect_running=True, process_probe=lambda n: [1])
    with pytest.raises(FileNotFoundError):
        printer.send(FileEntry(id="x", name="x", path=tmp_path / "no.step", kind="file"))
    bad = BambuStudioPrinter("", launcher, detect_running=True, process_probe=lambda n: [1])
    with pytest.raises(PrinterNotConfigured):
        bad.send(entry)
    assert launcher.calls == []


def test_launcher_error_propagates(exe, entry):
    def boom(argv):
        raise OSError("denied")

    printer = BambuStudioPrinter(exe, boom, detect_running=True, process_probe=lambda n: [])
    with pytest.raises(OSError):
        printer.send(entry)


# ------------------------------------------------------------ config parsing
@pytest.mark.parametrize(
    "value,expected",
    [(True, True), (False, False), ("1", True), ("true", True), ("True", True), ("0", False),
     ("false", False), ("", False), (1, True), (0, False), (None, False), ([], False)],
)
def test_read_single_instance_values(tmp_path, value, expected):
    assert read_single_instance(write_conf(tmp_path / "c.conf", value)) is expected


def test_read_without_trailer(tmp_path):
    assert read_single_instance(write_conf(tmp_path / "c.conf", True, trailer=False)) is True


def test_hash_trailer_with_indent_and_crlf(tmp_path):
    p = tmp_path / "c.conf"
    p.write_bytes(b'{"app": {"single_instance": "1"}}\r\n   # MD5 checksum abc\r\n')
    assert read_single_instance(p) is True


def test_corrupt_missing_and_odd_files(tmp_path):
    assert read_single_instance(tmp_path / "missing.conf") is False
    p = tmp_path / "bad.conf"
    p.write_text("{not json", encoding="utf-8")
    assert read_single_instance(p) is False
    p.write_text("", encoding="utf-8")
    assert read_single_instance(p) is False
    p.write_bytes(b"\xff\xfe\x00garbage")
    assert read_single_instance(p) is False
    p.write_text('{"other": 1}', encoding="utf-8")
    assert read_single_instance(p) is False
    p.write_text('{"app": 5}', encoding="utf-8")
    assert read_single_instance(p) is False
    p.write_text('{"app": {}}', encoding="utf-8")
    assert read_single_instance(p) is False
    p.write_text("[1, 2]", encoding="utf-8")
    assert read_single_instance(p) is False
    assert read_single_instance(tmp_path) is False  # a directory


def test_bambu_config_path_uses_appdata(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert bambu_config_path() == tmp_path / "BambuStudio" / "BambuStudio.conf"


def test_default_config_path_is_read_from_appdata_not_written(monkeypatch, tmp_path, exe, entry):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    conf = bambu_config_path()
    conf.parent.mkdir(parents=True)
    write_conf(conf, True)
    before = (conf.read_bytes(), conf.stat().st_mtime_ns)
    printer = BambuStudioPrinter(exe, FakeLauncher(), detect_running=True, process_probe=lambda n: [3],
                                 activate_window=lambda p: True)
    assert printer.send(entry).reused is True
    assert (conf.read_bytes(), conf.stat().st_mtime_ns) == before


def test_config_never_written(exe, tmp_path, entry):
    for single in (True, False):
        printer, _, _ = make(exe, tmp_path, single=single)
        conf = tmp_path / "BambuStudio.conf"
        before = (conf.read_bytes(), conf.stat().st_mtime_ns, hashlib.sha256(conf.read_bytes()).hexdigest())
        printer.send(entry)
        read_single_instance(conf)
        assert (conf.read_bytes(), conf.stat().st_mtime_ns,
                hashlib.sha256(conf.read_bytes()).hexdigest()) == before
    # no new files created next to it either
    assert sorted(p.name for p in tmp_path.iterdir()) == ["BambuStudio.conf", "bambu-studio.exe"]


def test_missing_config_with_running_instance_means_hint(exe, tmp_path, entry):
    printer = BambuStudioPrinter(exe, FakeLauncher(), detect_running=True, process_probe=lambda n: [1],
                                 config_path=tmp_path / "nope.conf")
    assert printer.send(entry) == SendResult(show_single_instance_hint=True)


def test_hint_text_mentions_single_instance():
    assert "single instance" in SINGLE_INSTANCE_HINT.lower()
