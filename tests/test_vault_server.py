"""ApiRepository against AJ's backend run locally (seeded by tools/seed_server.py).

Skipped when the backend cannot run (see tests/server_support.py).
"""

from __future__ import annotations

import pytest

from pdm_viewer.repository import ApiRepository
from pdm_viewer.repository.vault_api import (
    HttpTransport,
    NoPreview,
    NotConnected,
    NotFoundOnServer,
    NotRegistered,
    Unreachable,
    is_part_key,
)
from tests.server_support import closed_port_url, running_server


class CountingTransport:
    """Wraps the real transport and records every request."""

    def __init__(self, base_url: str) -> None:
        self._inner = HttpTransport(base_url)
        self.json_calls: list[str] = []
        self.downloads: list[str] = []

    def get_json(self, path, params=None, timeout=5.0):
        self.json_calls.append(path)
        return self._inner.get_json(path, params, timeout)

    def download(self, path, dest, timeout=600.0):
        self.downloads.append(path)
        return self._inner.download(path, dest, timeout)


@pytest.fixture
def transport(seeded_server_url) -> CountingTransport:
    return CountingTransport(seeded_server_url)


@pytest.fixture
def repo(seeded_server_url, transport, tmp_path) -> ApiRepository:
    return ApiRepository(seeded_server_url, tmp_path / "vault", transport=transport)


@pytest.fixture
def nums(seeded_server) -> dict[str, str]:
    """name -> part key of the seeded parts."""
    return seeded_server["keys"]


def test_health_and_me(repo):
    assert repo.health() is True
    me = repo.me()
    assert (me.login, me.name, me.role) == ("dev@local", "Dev User", "engineer")


def test_seed_keys_follow_the_naming_rule(nums):
    assert nums["base"] == "GB4-MEC-0001" and nums["pin"] == "GB4-MEC-0002" and nums["top"] == "GB4-ASM-0002"
    for key in nums.values():
        assert is_part_key(key)


def test_categories_come_from_the_server(repo):
    assert sorted(repo.load_categories()) == ["ASM", "ELE", "MEC", "PUR"]


def test_projects_and_subassemblies(repo):
    assert [e.id for e in repo.list("")] == ["GB4"]
    assert [e.id for e in repo.list("GB4")] == ["GB4/Pan base", "GB4/Tilt mechanism", "GB4/Laser mount"]
    with pytest.raises(NotFoundOnServer):
        repo.list("NOPE")


def test_parts_by_subassembly(repo, nums):
    pan = repo.list("GB4/Pan base")
    assert [e.id for e in pan] == sorted([nums["base"], nums["pin"], nums["top"]])
    base = next(e for e in pan if e.id == nums["base"])
    assert base.name == f"{nums['base']}  Base plate"
    tilt = {e.id: e for e in repo.list("GB4/Tilt mechanism")}
    assert set(tilt) == {nums["plate"], nums["subasm"]}
    assert tilt[nums["subasm"]].vault.kind == "assembly" and tilt[nums["plate"]].vault.kind == "part"
    assert tilt[nums["plate"]].vault.description == "Tilt plate"
    assert [e.id for e in repo.list("GB4/Laser mount")] == [nums["laser"]]
    assert repo.project_parts("GB4").truncated is False


def test_details_lock_holder_and_latest_version(repo, nums):
    plate = repo.details(nums["plate"])
    assert plate.locked_by == "dev@local" and plate.latest_version == 1
    assert plate.latest_step_sha256
    base = repo.details(nums["base"])
    assert base.locked_by is None and base.latest_version == 2
    laser = repo.details(nums["laser"])
    assert laser.locked_by == "dev@local" and laser.latest_version is None
    assert laser.latest_step_sha256 is None
    entry = repo.entry(nums["plate"])
    assert entry.vault.details_loaded and entry.vault.locked_by == "dev@local"


def test_versions_newest_first(repo, nums):
    versions = repo.versions(nums["base"])
    assert [v.number for v in versions] == [2, 1]
    assert all(v.author == "dev@local" and v.step_sha256 for v in versions)
    assert versions[0].step_sha256 != versions[1].step_sha256
    assert versions[0].comment == "Taller and wider"
    from pdm_viewer.repository.vault_api import parse_timestamp
    assert parse_timestamp(versions[0].created_at) >= parse_timestamp(versions[1].created_at)
    assert repo.versions(nums["laser"]) == []


def test_fetch_downloads_once(repo, transport, nums):
    path = repo.fetch(nums["base"])
    assert path.suffix == ".step" and path.stat().st_size > 100
    assert path.name == "GB4-MEC-0001_Base-plate@v2.step"  # the file name plus the version
    assert len(transport.downloads) == 1
    assert repo.fetch(nums["base"]) == path
    assert repo.fetch(f"{nums['base']}@2") == path
    assert len(transport.downloads) == 1
    # a fresh repository on the same cache finds the file by hash, without downloading
    second = ApiRepository("x", path.parents[3], transport=transport)
    assert second.fetch(nums["base"]) == path
    assert len(transport.downloads) == 1


def test_older_version_has_other_bytes(repo, nums):
    new, old = repo.fetch(nums["base"]), repo.fetch(f"{nums['base']}@1")
    assert new != old and new.read_bytes() != old.read_bytes()
    assert repo.entry(f"{nums['base']}@1").vault.version == 1


def test_assembly_step_resolves_children_by_file_name(repo, nums):
    path = repo.fetch(nums["top"])
    text = path.read_text(errors="replace")
    for name in ("GB4-MEC-0001_Base-plate", "GB4-MEC-0002_Pivot-pin", "GB4-ASM-0001_Tilt-sub-assembly",
                 "GB4-ASM-0002_Pan-assembly"):
        assert name in text  # product names are the part file names
    entry = repo.resolve_part("GB4-MEC-0002_Pivot-pin")
    assert entry is not None and entry.id == nums["pin"] and entry.vault.version is None
    older = repo.resolve_part("GB4-MEC-0001_Base-plate@v1")
    assert older is not None and older.id == f"{nums['base']}@1" and older.vault.version == 1


def test_where_used_shows_the_used_version(repo, nums):
    rows = repo.where_used(nums["base"])
    assert [(r.assembly, r.assembly_version, r.child_version, r.quantity) for r in rows] == [
        (nums["top"], 1, 1, 1)]
    assert rows[0].text() == "GB4-ASM-0002 (version 0001) uses version 0001, quantity 1"
    assert repo.details(nums["base"]).latest_version == 2  # latest is 0002, the assembly still uses 0001
    assert repo.where_used("GB4-MEC-9999") == []


def test_never_checked_in_part_has_no_preview(repo, nums):
    with pytest.raises(NoPreview) as info:
        repo.fetch(nums["laser"])
    assert "no pushed version" in info.value.message


def test_unknown_part(repo):
    with pytest.raises(NotFoundOnServer) as info:
        repo.details("GB4-MEC-9999")
    assert info.value.message == "Not found on the server: GB4-MEC-9999"
    with pytest.raises(NotFoundOnServer):
        repo.fetch("GB4-MEC-9999@1")


def test_proposed_project_parts_falls_back(seeded_server_url, nums, tmp_path):
    repo = ApiRepository(seeded_server_url, tmp_path / "v", use_proposed=True)
    result = repo.project_parts("GB4")  # the server has no /projects/{code}/parts
    assert {e.id for e in result.items} == set(nums.values()) and not result.truncated


def test_no_identity_gives_401(backend, tmp_path):
    with running_server(tmp_path / "data", dev_user=None) as url:
        repo = ApiRepository(url, tmp_path / "vault")
        assert repo.health() is True  # /health needs no identity
        with pytest.raises(NotConnected) as info:
            repo.me()
        assert info.value.message == "Not connected through Tailscale"
        with pytest.raises(NotConnected):
            repo.projects()


def test_unregistered_login_gives_403(backend, tmp_path):
    with running_server(tmp_path / "data", dev_user="nobody@local") as url:
        repo = ApiRepository(url, tmp_path / "vault")
        with pytest.raises(NotRegistered) as info:
            repo.me()
        assert info.value.message == "nobody@local is not a registered user"


def test_unreachable_on_a_closed_port(tmp_path):
    repo = ApiRepository(closed_port_url(), tmp_path / "vault")
    assert repo.health() is False
    with pytest.raises(Unreachable) as info:
        repo.me()
    assert info.value.message.startswith("Server unreachable: ") and info.value.reason
