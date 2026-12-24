"""ApiRepository, StepCache and parsing helpers with a fake transport (no network)."""

from __future__ import annotations

import hashlib
import io
import threading
import urllib.error
from datetime import timezone
from pathlib import Path

import pytest

from pdm_viewer.model.entry import VaultInfo
from pdm_viewer.repository import ApiRepository
from pdm_viewer.repository.vault_api import (
    HashMismatch,
    HttpTransport,
    NoPreview,
    NotConnected,
    NotFoundOnServer,
    NotRegistered,
    ServerError,
    StepCache,
    Unreachable,
    VaultError,
    format_version,
    DEFAULT_CATEGORIES,
    is_part_key,
    part_file_stem,
    part_number_from_name,
    parse_timestamp,
    step_file_name,
    vault_label,
)

PN = "GB4-MEC-0001"
PN2 = "GB4-MEC-0002"
STEP1 = b"step bytes version one"
STEP2 = b"step bytes version two"
SHA1 = hashlib.sha256(STEP1).hexdigest()
SHA2 = hashlib.sha256(STEP2).hexdigest()


def part_row(key: str = PN, sub: str = "Tilt mechanism", kind: str = "part",
             description: str = "Tilt bracket") -> dict:
    return {"key": key, "project": "GB4", "subassembly": sub, "kind": kind, "category": "MEC",
            "name": description.replace(" ", "-"),
            "description": description, "created_by": "dev@local",
            "created_at": "2026-12-04T23:00:34.123456"}


class FakeTransport:
    """Routes ``path`` (+ sorted params) to canned JSON; counts every call."""

    def __init__(self) -> None:
        self.routes: dict[str, object] = {
            "/health": {"ok": True},
            "/me": {"login": "dev@local", "name": "Dev User", "role": "engineer"},
            "/projects": {"GB4": ["Pan base", "Tilt mechanism"]},
            "/parts?project=GB4": [part_row(), part_row(PN2, "Pan base", description="Washer")],
            f"/parts/{PN}": {"part": part_row(), "locked_by": "dev@local", "latest_version": 2},
            f"/parts/{PN}/versions": [
                {"id": 2, "part_key": PN, "number": 2, "step_sha256": SHA2, "comment": "two",
                 "author": "dev@local", "created_at": "2026-12-04T23:00:34.123456"},
                {"id": 1, "part_key": PN, "number": 1, "step_sha256": SHA1, "comment": "one",
                 "author": "dev@local", "created_at": "2026-12-04T22:00:00"},
            ],
        }
        self.files: dict[str, bytes] = {
            f"/parts/{PN}/versions/1/step": STEP1,
            f"/parts/{PN}/versions/2/step": STEP2,
        }
        self.calls: list[str] = []
        self.downloads: list[str] = []
        self.timeouts: list[float] = []

    @staticmethod
    def _key(path: str, params: dict[str, str] | None) -> str:
        if params:
            return path + "?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        return path

    def get_json(self, path, params=None, timeout=5.0):
        key = self._key(path, params)
        self.calls.append(key)
        self.timeouts.append(timeout)
        value = self.routes.get(key)
        if isinstance(value, VaultError):
            raise value
        if value is None:
            raise NotFoundOnServer(path)
        return value

    def download(self, path, dest: Path, timeout=600.0):
        self.downloads.append(path)
        data = self.files.get(path)
        if data is None:
            raise NotFoundOnServer(path)
        dest.write_bytes(data)
        return hashlib.sha256(data).hexdigest()


@pytest.fixture
def fake() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def repo(fake, tmp_path) -> ApiRepository:
    return ApiRepository("http://x", tmp_path / "vault", transport=fake)


# ---------------------------------------------------------------- parsing
@pytest.mark.parametrize("name, expected", [
    # part file names: the same for every version -> (key, None)
    ("GB4-MEC-0001_Demo-block", ("GB4-MEC-0001", None)),
    ("GB4-ASM-0012_Pan-base", ("GB4-ASM-0012", None)),
    ("A1-PUR-9999_x", ("A1-PUR-9999", None)),
    ("GB4-MEC-10000_x", ("GB4-MEC-10000", None)),  # at least 4 digits
    ("GB4-X-MEC-0001_x", ("GB4-X-MEC-0001", None)),  # the server allows hyphens in a project code
    ("GB4-MEC-0042_Tilt-bracket-1", ("GB4-MEC-0042", None)),
    ("  GB4-MEC-0003_Tilt-bracket  ", ("GB4-MEC-0003", None)),
    # copies of an older version -> (key, version)
    ("GB4-MEC-0001_Demo-block@v2", ("GB4-MEC-0001", 2)),
    ("GB4-MEC-0001_Demo-block@v12", ("GB4-MEC-0001", 12)),
    # not vault parts
    ("gb4-mec-0003_x", None),  # lower-case project
    ("GB4-mec-0003_x", None),  # lower-case category
    ("GB4-PRT-0001_x", None),  # not a category
    ("GB4-MEC-003_x", None),  # fewer than 4 digits
    ("GB4-MEC-0001", None),  # a bare key is not a file name
    ("GB4-PRT-0001", None),
    ("GB4-MEC-0001_", None),
    ("GB4-MEC-0001_Bracket_with_underscores", None),  # the server's slug has only letters, digits and "-"
    ("GB4-MEC-0001_x@v0", None),  # versions start at 1
    ("GB4-MEC-0001_x@2", None),
    ("GB4-MEC_Tilt-bracket", None),  # the old description key
    ("GB4-MEC-0001@v2", None),
    ("bracket", None),
    ("", None),
])
def test_part_number_from_name(name, expected):
    assert part_number_from_name(name) == expected


def test_categories_can_come_from_the_server():
    assert part_number_from_name("GB4-HYD-0001_x") is None
    assert part_number_from_name("GB4-HYD-0001_x", ("HYD",)) == ("GB4-HYD-0001", None)


@pytest.mark.parametrize("key, ok", [
    ("GB4-MEC-0001", True), ("GB4-MEC-12345", True), ("GB4-HYD-0001", True),
    ("GB4-MEC-001", False), ("GB4-MEC_Tilt-bracket", False), ("GB4-MEC-0001_x", False),
    ("gb4-MEC-0001", False), ("GB4-MEC-0001\n", False),
])
def test_is_part_key(key, ok):
    assert is_part_key(key) is ok


def test_file_names_and_labels():
    assert [format_version(n) for n in (1, 3, 12, 9999)] == ["0001", "0003", "0012", "9999"]
    assert part_file_stem("GB4-MEC-0001", "Demo block!") == "GB4-MEC-0001_Demo-block"
    assert step_file_name("GB4-MEC-0001", "Demo-block", 3) == "GB4-MEC-0001_Demo-block@v3.step"
    assert part_number_from_name("GB4-MEC-0001_Demo-block@v3") == ("GB4-MEC-0001", 3)
    assert vault_label("GB4-MEC-0001", "Demo block", 3) == "GB4-MEC-0001  Demo block  \u00b7 0003"
    assert vault_label("GB4-MEC-0001", "Demo block") == "GB4-MEC-0001  Demo block"
    assert vault_label("GB4-MEC-0001") == "GB4-MEC-0001"


def test_categories_loaded_from_the_server_or_the_four_built_in(repo, fake):
    assert repo.known_categories() == DEFAULT_CATEGORIES and fake.calls == []
    assert repo.load_categories() == DEFAULT_CATEGORIES  # no route: 404, the built-in codes stay
    fake.routes["/categories"] = [{"code": "HYD", "name": "Hydraulic"}, {"code": "MEC", "name": "Mechanical"}]
    assert repo.load_categories() == ("HYD", "MEC")
    entry = repo.resolve_part("GB4-HYD-0001_Ram")
    assert entry is not None and entry.vault.part_number == "GB4-HYD-0001"
    fake.routes["/categories"] = Unreachable()
    assert repo.load_categories() == ("HYD", "MEC")


@pytest.mark.parametrize("text", [
    "2026-12-04T23:00:34.123456", "2026-12-04T23:00:34", "2026-12-04T23:00:34Z",
    "2026-12-04T23:00:34.5+00:00", "2026-12-05T01:00:34+02:00",
])
def test_parse_timestamp_is_utc(text):
    parsed = parse_timestamp(text)
    assert parsed.tzinfo is not None and parsed.utcoffset().total_seconds() == 0
    assert parsed.astimezone(timezone.utc).hour == 23
    assert parsed.year == 2026 and parsed.day == 4


def test_parse_timestamp_microseconds():
    assert parse_timestamp("2026-12-04T23:00:34.123456").microsecond == 123456


# ---------------------------------------------------------------- errors
def test_error_messages():
    assert NotConnected().message == "Not connected through Tailscale" and NotConnected().status == 401
    assert NotRegistered("Login not registered: x").message == "Login not registered: x"
    assert NotFoundOnServer(PN).message == f"Not found on the server: {PN}"
    assert ServerError(500).message == "Server error 500"
    assert ServerError(418).message == "Server error 418"
    assert Unreachable().message == "Server unreachable"
    assert Unreachable("no answer").message == "Server unreachable: no answer"
    assert NoPreview(PN, 3).message == f"No preview: version 0003 of {PN} has no STEP"
    assert str(NotConnected()) == "Not connected through Tailscale"
    assert issubclass(Unreachable, VaultError) and issubclass(VaultError, OSError)


class _FakeResponse(io.BytesIO):
    status = 200


def _http_error(code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://x/p", code, "err", {}, io.BytesIO(body))


@pytest.mark.parametrize("code, body, exc, message", [
    (401, b'{"detail": "Not authenticated"}', NotConnected, "Not connected through Tailscale"),
    (403, b'{"detail": "Login not registered: bob@x"}', NotRegistered, "Login not registered: bob@x"),
    (404, b'{"detail": "Part not found"}', NotFoundOnServer, "Not found on the server: /parts/X"),
    (500, b"Internal Server Error (plain text)", ServerError, "Server error 500"),
    (502, b"<html>bad gateway</html>", ServerError, "Server error 502"),
    (422, b'{"detail": [{"loc": ["body"], "msg": "bad", "type": "x"}]}', ServerError, "Server error 422"),
])
def test_http_transport_maps_statuses(code, body, exc, message):
    transport = HttpTransport("http://x")

    def fail(request, timeout=None):
        raise _http_error(code, body)

    transport._opener.open = fail  # type: ignore[method-assign]
    with pytest.raises(exc) as info:
        transport.get_json("/parts/X")
    assert info.value.message == message and info.value.status == code


@pytest.mark.parametrize("error", [
    urllib.error.URLError(ConnectionRefusedError("refused")),
    urllib.error.URLError("dns"),
    TimeoutError("timed out"),
    ConnectionResetError("reset"),
])
def test_http_transport_unreachable(error):
    transport = HttpTransport("http://x")

    def fail(request, timeout=None):
        raise error

    transport._opener.open = fail  # type: ignore[method-assign]
    with pytest.raises(Unreachable):
        transport.get_json("/health")


def test_http_transport_get_only_and_timeouts(tmp_path):
    transport = HttpTransport("http://x")
    seen = []

    def opener(request, timeout=None):
        seen.append((request.get_method(), request.full_url, timeout))
        return _FakeResponse(b'{"ok": true}' if "health" in request.full_url else b"abc")

    transport._opener.open = opener  # type: ignore[method-assign]
    assert transport.get_json("/health") == {"ok": True}
    sha = transport.download("/parts/X/versions/1/step", tmp_path / "f.step")
    assert sha == hashlib.sha256(b"abc").hexdigest()
    assert (tmp_path / "f.step").read_bytes() == b"abc"
    assert [m for m, _, _ in seen] == ["GET", "GET"]
    assert seen[0][2] == 5.0 and seen[1][2] == 600.0


# ---------------------------------------------------------------- caching and listing
def test_projects_and_list_levels(repo, fake):
    assert repo.projects() == {"GB4": ["Pan base", "Tilt mechanism"]}
    top = repo.list("")
    assert [(e.id, e.kind) for e in top] == [("GB4", "folder")]
    subs = repo.list("GB4")
    assert [e.id for e in subs] == ["GB4/Pan base", "GB4/Tilt mechanism"]
    parts = repo.list("GB4/Tilt mechanism")
    assert [e.id for e in parts] == [PN]
    entry = parts[0]
    assert entry.kind == "file" and entry.path is None
    assert entry.vault.part_number == PN and entry.vault.subassembly == "Tilt mechanism"
    assert entry.vault.description == "Tilt bracket" and not entry.vault.details_loaded
    assert fake.calls.count("/projects") == 1  # cached across the three list calls


def test_list_unknown_folder(repo):
    with pytest.raises(NotFoundOnServer):
        repo.list("NOPE")
    with pytest.raises(NotFoundOnServer):
        repo.list("GB4/Nope")


def test_project_parts_cached_and_truncated(repo, fake):
    first = repo.project_parts("GB4")
    assert [e.id for e in first.items] == [PN, PN2] and not first.truncated
    repo.project_parts("GB4")
    repo.list("GB4/Pan base")
    assert fake.calls.count("/parts?project=GB4") == 1
    repo.invalidate()
    repo.project_parts("GB4")
    assert fake.calls.count("/parts?project=GB4") == 2


def test_truncated_at_fifty(repo, fake):
    fake.routes["/parts?project=GB4"] = [part_row(f"GB4-MEC-{i:04d}") for i in range(1, 51)]
    assert repo.project_parts("GB4").truncated
    repo.invalidate()
    fake.routes["/parts?project=GB4"] = [part_row(f"GB4-MEC-{i:04d}") for i in range(1, 50)]
    assert not repo.project_parts("GB4").truncated


def test_details_and_versions_cached(repo, fake):
    details = repo.details(PN)
    assert details.locked_by == "dev@local" and details.latest_version == 2
    assert details.latest_step_sha256 == SHA2 and details.locked_at is None
    repo.details(PN)
    repo.versions(PN)
    assert fake.calls.count(f"/parts/{PN}") == 1 and fake.calls.count(f"/parts/{PN}/versions") == 1
    repo.details(PN, refresh=True)
    assert fake.calls.count(f"/parts/{PN}") == 2 and fake.calls.count(f"/parts/{PN}/versions") == 2
    assert [v.number for v in repo.versions(PN)] == [2, 1]


def test_details_keeps_locked_at_when_present(repo, fake):
    fake.routes[f"/parts/{PN}"] = {"part": part_row(), "locked_by": None, "latest_version": 2,
                                   "locked_at": "2026-12-04T23:00:34.123456"}
    assert repo.details(PN).locked_at == "2026-12-04T23:00:34.123456"


def test_details_unpushed_part_skips_versions_call(repo, fake):
    fake.routes[f"/parts/{PN}"] = {"part": part_row(), "locked_by": "dev@local", "latest_version": None}
    details = repo.details(PN)
    assert details.latest_version is None and details.latest_step_sha256 is None
    assert f"/parts/{PN}/versions" not in fake.calls


def test_unknown_part_is_not_found_with_part_number(repo):
    with pytest.raises(NotFoundOnServer) as info:
        repo.details("GB4-MEC-9999")
    assert info.value.message == "Not found on the server: GB4-MEC-9999"


def test_entry_with_details_and_version(repo):
    latest = repo.entry(PN)
    assert latest.id == PN and latest.vault.details_loaded and latest.vault.version is None
    assert latest.vault.latest_version == 2 and latest.vault.step_sha256 == SHA2
    assert latest.vault.locked_by == "dev@local"
    old = repo.entry(f"{PN}@1")
    assert old.id == f"{PN}@1" and old.vault.version == 1 and old.vault.step_sha256 == SHA1
    with pytest.raises(NotFoundOnServer):
        repo.entry(f"{PN}@9")
    with pytest.raises(NotFoundOnServer):
        repo.entry("bracket")


def test_list_entries_pick_up_loaded_details(repo):
    repo.project_parts("GB4")
    repo.details(PN)
    entry = next(e for e in repo.list("GB4/Tilt mechanism") if e.id == PN)
    assert entry.vault.details_loaded and entry.vault.locked_by == "dev@local"
    assert entry.vault.latest_version == 2


# ---------------------------------------------------------------- fetch
def test_fetch_downloads_once(repo, fake):
    path = repo.fetch(PN)
    assert path.read_bytes() == STEP2 and path.name == "GB4-MEC-0001_Tilt-bracket@v2.step"
    assert path.parent.name == SHA2 and path.parent.parent.name == SHA2[:2]
    assert len(fake.downloads) == 1
    assert repo.fetch(PN) == path and repo.fetch(f"{PN}@2") == path
    assert len(fake.downloads) == 1
    assert repo.cached_step(SHA2) == path and repo.cached_step(SHA1) is None


def test_fetch_survives_a_new_session(repo, fake, tmp_path):
    first = repo.fetch(f"{PN}@1")
    second = ApiRepository("http://x", tmp_path / "vault", transport=fake)
    assert second.fetch(f"{PN}@1") == first
    assert len(fake.downloads) == 1  # the new session only looked the hash up


def test_fetch_old_version_differs(repo):
    new, old = repo.fetch(PN), repo.fetch(f"{PN}@1")
    assert new != old and old.read_bytes() == STEP1 and new.read_bytes() == STEP2


def test_json_calls_use_the_short_timeout(repo, fake):
    repo.fetch(PN)
    assert set(fake.timeouts) == {5.0}


def test_fetch_hash_mismatch(repo, fake, tmp_path):
    fake.files[f"/parts/{PN}/versions/2/step"] = b"corrupted"
    # The fake reports the hash of what it wrote, so it disagrees with the version's sha.
    with pytest.raises(HashMismatch) as info:
        repo.fetch(PN)
    assert info.value.message == f"Download of {PN} version 0002 failed its hash check"
    assert repo.cached_step(SHA2) is None
    assert not list((tmp_path / "vault").rglob("*.tmp")) and not list((tmp_path / "vault").rglob("*.step"))


def test_fetch_no_preview(repo, fake):
    fake.routes[f"/parts/{PN}/versions"] = [
        {"id": 1, "number": 1, "step_sha256": None, "comment": "", "author": "a", "created_at": ""}]
    fake.routes[f"/parts/{PN}"] = {"part": part_row(), "locked_by": None, "latest_version": 1}
    with pytest.raises(NoPreview) as info:
        repo.fetch(PN)
    assert info.value.message == f"No preview: version 0001 of {PN} has no STEP"
    assert fake.downloads == []


def test_fetch_never_pushed(repo, fake):
    fake.routes[f"/parts/{PN}"] = {"part": part_row(), "locked_by": "dev@local", "latest_version": None}
    with pytest.raises(NoPreview) as info:
        repo.fetch(PN)
    assert info.value.message == f"{PN} has no pushed version yet"


def test_fetch_unknown_version_and_bad_id(repo):
    with pytest.raises(NotFoundOnServer):
        repo.fetch(f"{PN}@7")
    with pytest.raises(NotFoundOnServer):
        repo.fetch("not-a-part")
    with pytest.raises(NotFoundOnServer):
        repo.fetch(f"{PN}@x")


def test_two_threads_download_once(repo, fake):
    results: list[Path] = []
    gate = threading.Barrier(4)

    def work():
        gate.wait()
        results.append(repo.fetch(PN))

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(results)) == 1 and len(fake.downloads) == 1


# ---------------------------------------------------------------- StepCache
def test_step_cache_put_and_get(tmp_path):
    cache = StepCache(tmp_path / "step")
    assert cache.get(SHA1) is None and cache.get("../evil") is None

    def writer(tmp: Path) -> str:
        tmp.write_bytes(STEP1)
        return SHA1

    path = cache.put_download(SHA1, "a.step", writer)
    assert path == tmp_path / "step" / SHA1[:2] / SHA1 / "a.step" and cache.get(SHA1) == path
    # the same bytes under another version's name: a local copy, never a second download
    other = cache.put_download(SHA1, "b.step", lambda tmp: pytest.fail("downloaded again"))
    assert other == path.parent / "b.step" and other.read_bytes() == STEP1
    assert cache.get(SHA1, "b.step") == other and cache.get(SHA1, "a.step") == path


# ---------------------------------------------------------------- resolve and proposed
def test_resolve_part_makes_no_request(repo, fake):
    old = repo.resolve_part("GB4-MEC-0001_Tilt-bracket@v1")
    assert old is not None and old.id == f"{PN}@1" and old.path is None
    assert old.vault == VaultInfo(part_number=PN, description="Tilt-bracket", version=1)
    assert old.name == f"{PN}  Tilt-bracket  \u00b7 0001"
    latest = repo.resolve_part("GB4-MEC-0001_Tilt-bracket")  # the product name inside a STEP
    assert latest is not None and latest.id == PN and latest.vault.version is None
    by_key = repo.resolve_part(PN)
    assert by_key is not None and by_key.id == PN and by_key.vault == VaultInfo(part_number=PN)
    assert repo.resolve_part("bracket") is None
    assert fake.calls == []
    repo.project_parts("GB4")
    repo.details(PN)
    fake.calls.clear()
    known = repo.resolve_part("GB4-MEC-0001_Tilt-bracket")
    assert known.vault.description == "Tilt bracket" and known.vault.details_loaded
    assert known.vault.locked_by == "dev@local" and fake.calls == []
    assert known.name == f"{PN}  Tilt bracket  \u00b7 0002"


def test_two_versions_with_the_same_bytes_get_their_own_file_names(repo, fake):
    fake.routes[f"/parts/{PN}/versions"] = [
        {"id": n, "number": n, "step_sha256": SHA1, "comment": "", "author": "a", "created_at": ""}
        for n in (2, 1)]
    fake.files[f"/parts/{PN}/versions/2/step"] = STEP1
    first, second = repo.fetch(f"{PN}@1"), repo.fetch(f"{PN}@2")
    assert first.name.endswith("@v1.step") and second.name.endswith("@v2.step")
    assert len(fake.downloads) == 1


def test_remote_flag_and_no_root(repo):
    assert ApiRepository.is_remote is True and not hasattr(repo, "root")


def test_proposed_off_never_calls_proposed_route(repo, fake):
    repo.project_parts("GB4")
    assert "/projects/GB4/parts" not in fake.calls


def test_proposed_on_uses_route_without_cap(tmp_path, fake):
    repo = ApiRepository("http://x", tmp_path / "v", transport=fake, use_proposed=True)
    rows = []
    for i in range(1, 61):
        row = part_row(f"GB4-MEC-{i:04d}")
        row.update({"locked_by": "dev@local" if i == 1 else None, "latest_version": 3,
                    "latest_step_sha256": SHA1, "latest_thumbnail_sha256": None})
        rows.append(row)
    fake.routes["/projects/GB4/parts"] = rows
    result = repo.project_parts("GB4")
    assert len(result.items) == 60 and not result.truncated
    assert "/parts?project=GB4" not in fake.calls
    first = result.items[0]
    assert first.vault.details_loaded and first.vault.locked_by == "dev@local"
    assert first.vault.latest_version == 3 and first.vault.step_sha256 == SHA1
    fake.calls.clear()
    repo.details("GB4-MEC-0001")  # already known from the list
    assert fake.calls == []


@pytest.mark.parametrize("error", [NotFoundOnServer("/projects/GB4/parts"), ServerError(500)])
def test_proposed_falls_back_on_errors(tmp_path, fake, error):
    repo = ApiRepository("http://x", tmp_path / "v", transport=fake, use_proposed=True)
    fake.routes["/projects/GB4/parts"] = error
    result = repo.project_parts("GB4")
    assert [e.id for e in result.items] == [PN, PN2]
    assert "/parts?project=GB4" in fake.calls


@pytest.mark.parametrize("error", [NotConnected(), NotRegistered("no"), Unreachable()])
def test_proposed_does_not_mask_connection_errors(tmp_path, fake, error):
    repo = ApiRepository("http://x", tmp_path / "v", transport=fake, use_proposed=True)
    fake.routes["/projects/GB4/parts"] = error
    with pytest.raises(type(error)):
        repo.project_parts("GB4")
    assert "/parts?project=GB4" not in fake.calls


def test_me_defaults_is_admin_false(repo, fake):
    me = repo.me()
    assert (me.login, me.name, me.role, me.is_admin) == ("dev@local", "Dev User", "engineer", False)
    fake.routes["/me"] = {"login": "l", "name": "L", "role": "lead", "is_admin": True, "extra": 1}
    assert repo.me().is_admin is True


def test_health(repo, fake):
    assert repo.health() is True
    fake.routes["/health"] = Unreachable()
    assert repo.health() is False
