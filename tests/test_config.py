"""Settings persistence and executable detection."""

import json

import pytest

from pdm_viewer import config
from pdm_viewer.config import (
    Settings,
    detect_bambu_studio,
    detect_solidworks,
    load_settings,
    save_settings,
)


def test_settings_round_trip(tmp_path, monkeypatch):
    target = tmp_path / "sub" / "settings.json"
    monkeypatch.setenv(config.CONFIG_ENV_VAR, str(target))
    assert config.settings_path() == target

    original = Settings(
        repository_root=str(tmp_path),
        solidworks_exe=r"C:\sw\SLDWORKS.exe",
        bambu_studio_exe=r"C:\bambu\bambu-studio.exe",
        cache_dir=str(tmp_path / "cache"),
        theme="light",
    )
    written = save_settings(original)
    assert written == target and target.is_file()
    assert json.loads(target.read_text(encoding="utf-8"))["theme"] == "light"
    assert load_settings() == original


def test_load_missing_file_gives_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv(config.CONFIG_ENV_VAR, str(tmp_path / "missing.json"))
    settings = load_settings()
    assert settings.theme == "dark"
    assert settings.repository_root == str(config.DEFAULT_REPOSITORY_ROOT)
    assert settings.cache_dir.endswith("PDMViewer\\cache")


def test_load_ignores_unknown_keys(tmp_path, monkeypatch):
    target = tmp_path / "settings.json"
    target.write_text(json.dumps({"theme": "light", "bogus": 1}), encoding="utf-8")
    monkeypatch.setenv(config.CONFIG_ENV_VAR, str(target))
    assert load_settings().theme == "light"


def test_detect_helpers_return_str():
    sw = detect_solidworks()
    bambu = detect_bambu_studio()
    assert isinstance(sw, str) and isinstance(bambu, str)
    if sw:
        assert sw.lower().endswith("sldworks.exe")
    if bambu:
        assert bambu.lower().endswith("bambu-studio.exe")


def test_frozen_default_root_is_documents(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "Documents").mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(config.sys, "frozen", True, raising=False)
    assert config.default_repository_root() == home / "Documents"
    monkeypatch.setenv(config.CONFIG_ENV_VAR, str(tmp_path / "missing.json"))
    assert load_settings().repository_root == str(home / "Documents")
    # No Documents folder: the home folder.
    (home / "Documents").rmdir()
    assert config.default_repository_root() == home


def test_dev_default_root(monkeypatch):
    monkeypatch.delattr(config.sys, "frozen", raising=False)
    assert config.default_repository_root() == config.DEFAULT_REPOSITORY_ROOT


def test_recent_roots(tmp_path, monkeypatch):
    monkeypatch.setenv(config.CONFIG_ENV_VAR, str(tmp_path / "settings.json"))
    s = Settings(repository_root="x", solidworks_exe="", bambu_studio_exe="", cache_dir="c")
    for i in range(10):
        config.add_recent_root(s, f"C:/r{i}")
    assert len(s.recent_repository_roots) == config.MAX_RECENT_ROOTS
    assert s.recent_repository_roots[0] == "C:/r9"
    config.add_recent_root(s, "c:/R5/")  # same folder, other spelling: moved to the front
    assert s.recent_repository_roots[0] == "c:/R5/"
    assert sum(1 for r in s.recent_repository_roots if r.lower().rstrip("/") == "c:/r5") == 1
    save_settings(s)
    assert load_settings().recent_repository_roots == s.recent_repository_roots


def test_recent_roots_bad_json_value(tmp_path, monkeypatch):
    target = tmp_path / "settings.json"
    target.write_text(json.dumps({"recent_repository_roots": "notalist", "theme": "light"}), encoding="utf-8")
    monkeypatch.setenv(config.CONFIG_ENV_VAR, str(target))
    assert load_settings().recent_repository_roots == []


# ------------------------------------------------------------------ Phase 8: repository source
def test_vault_defaults():
    s = Settings()
    assert s.repository_source == "folder"
    assert s.server_url == "http://127.0.0.1:8000"
    assert s.use_proposed_endpoints is False


@pytest.mark.parametrize(
    "raw,expected",
    [("server", "server"), (" Server ", "server"), ("folder", "folder"), ("ftp", "folder"), (3, "folder"), (None, "folder")],
)
def test_repository_source_normalised(raw, expected):
    assert Settings(repository_source=raw).repository_source == expected


def test_vault_settings_round_trip_and_bad_values(tmp_path, monkeypatch):
    target = tmp_path / "settings.json"
    monkeypatch.setenv(config.CONFIG_ENV_VAR, str(target))
    save_settings(Settings(repository_source="server", server_url="http://tail:9000", use_proposed_endpoints=True))
    loaded = load_settings()
    assert (loaded.repository_source, loaded.server_url, loaded.use_proposed_endpoints) == (
        "server", "http://tail:9000", True)
    target.write_text(json.dumps({"repository_source": "cloud", "use_proposed_endpoints": "maybe"}), encoding="utf-8")
    loaded = load_settings()
    assert loaded.repository_source == "folder" and loaded.use_proposed_endpoints is False


@pytest.mark.parametrize(
    "url,ok",
    [
        ("http://127.0.0.1:8000", True),
        ("https://pdm.tail1234.ts.net", True),
        ("http://host:8000/api", True),
        ("", False),
        ("   ", False),
        ("127.0.0.1:8000", False),
        ("ftp://host", False),
        ("http://", False),
        ("http://host:notaport", False),
    ],
)
def test_validate_server_url(url, ok):
    assert (config.validate_server_url(url) == "") is ok
