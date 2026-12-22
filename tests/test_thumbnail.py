"""Software thumbnails: render, cache, off-thread use, and the OCCT lock in load_step."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from PySide6.QtGui import QImage

from pdm_viewer.cache.tessellation_cache import TessellationCache, file_sha256
from pdm_viewer.model import loader
from pdm_viewer.model.loader import OCC_LOCK, load_step
from pdm_viewer.viewer import thumbnail
from pdm_viewer.viewer.thumbnail import ThumbnailCache, make_thumbnail, render_thumbnail

FIXTURES = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(scope="module")
def box():
    return load_step(FIXTURES / "box.step")


@pytest.fixture(scope="module")
def asm():
    return load_step(FIXTURES / "asm_demo.step")


def _pixels(image: QImage):
    image = image.convertToFormat(QImage.Format.Format_ARGB32)
    return [image.pixelColor(x, y) for y in range(image.height()) for x in range(image.width())]


def _opaque(image: QImage):
    return [c for c in _pixels(image) if c.alpha() == 255]


def test_box_render(qapp, box):
    img = render_thumbnail(box, 256)
    assert (img.width(), img.height()) == (256, 256)
    assert img.hasAlphaChannel()
    px = _pixels(img)
    assert any(c.alpha() == 0 for c in px)  # transparent background
    opaque = _opaque(img)
    assert len(opaque) > 256 * 256 * 0.1
    shades = {(c.red(), c.green(), c.blue()) for c in opaque}
    assert len(shades) >= 3  # three visible faces shade differently


def test_other_size(qapp, box):
    img = render_thumbnail(box, 96)
    assert (img.width(), img.height()) == (96, 96)


def test_asm_colours_and_time(qapp, asm):
    t0 = time.perf_counter()
    img = render_thumbnail(asm, 256)
    elapsed = time.perf_counter() - t0
    print(f"\nrender_thumbnail(asm_demo, 256) took {elapsed * 1000:.1f} ms")
    assert elapsed < 1.0
    opaque = _opaque(img)
    assert len(opaque) > 1000
    red = sum(1 for c in opaque if c.red() > 120 and c.red() > c.green() + 50 and c.red() > c.blue() + 50)
    blue = sum(1 for c in opaque if c.blue() > 120 and c.blue() > c.red() + 40 and c.blue() > c.green() + 20)
    green = sum(1 for c in opaque if c.green() > 120 and c.green() > c.red() + 30 and c.green() > c.blue() + 30)
    assert red > 200 and blue > 200 and green > 100, (red, green, blue)


def test_default_colour_when_none(qapp, box):
    assert all(v is None for v in box.colors.values())
    opaque = _opaque(render_thumbnail(box, 128))
    grey = [c for c in opaque if abs(c.red() - c.blue()) < 12]
    assert len(grey) > len(opaque) * 0.9


def test_triangulation_present_on_cache_hit(qapp, tmp_path, asm):
    cache = TessellationCache(tmp_path / "tess")
    src = FIXTURES / "asm_demo.step"
    first = load_step(src, cache=cache)
    second = load_step(src, cache=cache)
    assert not first.from_cache and second.from_cache
    a = _pixels(render_thumbnail(first, 128))
    b = _pixels(render_thumbnail(second, 128))
    assert sum(1 for c in b if c.alpha() == 255) > 500
    assert [c.rgba() for c in a] == [c.rgba() for c in b]


def test_triangle_cap(qapp, asm, monkeypatch):
    monkeypatch.setattr(thumbnail, "MAX_TRIANGLES", 40)
    tris, _ = thumbnail._collect(asm, 40)
    assert 0 < len(tris) <= 60
    assert len(_opaque(render_thumbnail(asm, 64))) > 0
    # deterministic
    again, _ = thumbnail._collect(asm, 40)
    assert tris == again


def test_thumbnail_cache_round_trip(qapp, tmp_path, box):
    cache = ThumbnailCache(tmp_path / "thumbs")
    sha = "ab" + "0" * 62
    assert cache.get(sha) is None
    path = cache.put(sha, render_thumbnail(box, 64))
    assert path == cache.path_for(sha) and path.is_file()
    assert cache.get(sha) == path
    assert not list((tmp_path / "thumbs").rglob("*.tmp"))
    loaded = QImage(str(path))
    assert (loaded.width(), loaded.height()) == (64, 64)


def test_make_thumbnail_cached(qapp, tmp_path, monkeypatch):
    thumbs = ThumbnailCache(tmp_path / "thumbs")
    src = FIXTURES / "box.step"
    sha = file_sha256(src)
    first = make_thumbnail(src, sha, thumbs, TessellationCache(tmp_path / "tess"), size=64)
    assert first.is_file()

    def boom(*_a, **_k):
        raise AssertionError("load_step must not be called on a thumbnail cache hit")

    monkeypatch.setattr(thumbnail, "load_step", boom)
    assert make_thumbnail(src, sha, thumbs, size=64) == first


def test_make_thumbnail_in_thread(qapp, tmp_path):
    thumbs = ThumbnailCache(tmp_path / "thumbs")
    src = FIXTURES / "asm_demo.step"
    sha = file_sha256(src)
    result: dict = {}

    def work():
        try:
            result["path"] = make_thumbnail(src, sha, thumbs, TessellationCache(tmp_path / "tess"), size=128)
        except BaseException as exc:  # noqa: BLE001
            result["error"] = exc

    th = threading.Thread(target=work)
    th.start()
    th.join(60)
    assert not th.is_alive()
    assert "error" not in result, result.get("error")
    assert QImage(str(result["path"])).width() == 128


def test_load_step_holds_occ_lock(qapp, monkeypatch):
    """load_step waits while another thread holds OCC_LOCK, then proceeds."""
    held = threading.Event()
    release = threading.Event()

    def holder():
        with OCC_LOCK:
            held.set()
            release.wait(10)

    th = threading.Thread(target=holder)
    th.start()
    assert held.wait(5)
    done = threading.Event()
    box: dict = {}

    def loading():
        box["model"] = load_step(FIXTURES / "box.step")
        done.set()

    loader_thread = threading.Thread(target=loading)
    loader_thread.start()
    assert not done.wait(0.5)  # blocked on the lock
    release.set()
    th.join(5)
    assert done.wait(30)
    loader_thread.join(5)
    assert box["model"].part_count == 1
    assert loader.OCC_LOCK is OCC_LOCK
