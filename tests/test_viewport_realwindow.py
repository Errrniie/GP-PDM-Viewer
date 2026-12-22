"""Real-window checks of the viewport backends (the offscreen suite cannot see these).

``tests/conftest.py`` forces ``QT_QPA_PLATFORM=offscreen`` for the pytest process, so
every real-window scenario runs in a **subprocess with the variable removed** (the
worker script below is written to a scratch folder and run with the project's Python).
The whole module is skipped when no interactive Windows desktop is available (probe
subprocess) or when ``PDM_VIEWER_NO_REALWINDOW=1``.

Covered: dock-sweep benchmark (GL, mean < 60 ms/step; native was ~610), ``screenshot()``
PNG and ``QWidget.grab()`` of the GL viewport, GL-vs-native ``Dump`` pixel comparison for
iso / selected / section with capping / hidden, right-drag pan and right-click through
real window events, reparenting the GL viewport, ``--smoke`` / ``--screenshot`` /
``--window-screenshot`` exit codes for both backends, and closing the window after a load.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from PySide6.QtGui import QImage

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VENV_PYTHON = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
ASM = PROJECT_ROOT / "tests" / "fixtures" / "asm_demo.step"
BACKENDS = ("gl", "native")

SWEEP_LIMIT_MS = 60.0
SWEEP_ATTEMPTS = 3

# Pixel comparison tolerances for GL vs native (measured: both are bit-identical, max 0).
MAX_MEAN_DIFF = 0.5
MAX_BAD_FRACTION = 0.002  # fraction of pixels whose largest channel differs by more than 8

WORKER = textwrap.dedent(
    r'''
    """Real-window worker. usage: worker.py MODE BACKEND OUTDIR PROJECT_ROOT
    modes: probe | sweep | states | close_after_load | reparent
    Writes OUTDIR/<mode>_<backend>.json (and PNGs).
    """
    import json
    import os
    import statistics
    import sys
    import time
    from pathlib import Path

    mode, backend, out, root = sys.argv[1], sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])
    sys.path.insert(0, str(root))
    out.mkdir(parents=True, exist_ok=True)
    ASM = root / "tests" / "fixtures" / "asm_demo.step"


    def emit(data):
        (out / f"{mode}_{backend}.json").write_text(json.dumps(data, indent=1), encoding="utf-8")


    from PySide6.QtCore import QEvent, QPoint, QPointF, QSettings, Qt
    from PySide6.QtGui import QGuiApplication, QMouseEvent
    from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

    app = QApplication(sys.argv[:1])

    if mode == "probe":
        emit({"platform": QGuiApplication.platformName(), "screens": len(QGuiApplication.screens())})
        sys.exit(0)

    from pdm_viewer.viewer import SectionState, Viewport, set_backend

    set_backend(backend)
    from pdm_viewer.ui.main_window import MainWindow


    def pump(ms):
        end = time.time() + ms / 1000
        while time.time() < end:
            app.processEvents()
            time.sleep(0.005)


    def make_window():
        settings = QSettings(str(out / f"{mode}_{backend}_qt.ini"), QSettings.Format.IniFormat)
        settings.clear()
        w = MainWindow(settings)
        w.show_error_dialogs = False
        w.resize(1400, 860)
        w.show()
        return w


    def load(w):
        loaded = []
        w.model_loaded.connect(loaded.append)
        w.open_file(ASM)
        t0 = time.time()
        while not loaded and time.time() - t0 < 120:
            app.processEvents()
            time.sleep(0.01)
        if not loaded:
            raise SystemExit("load timed out")
        pump(600)


    def quiet(vp):
        # Insulate from reference-plane / view-cube work: dump parts + background + triad only.
        if hasattr(vp, "set_overlays"):
            vp.set_overlays({n: False for n in vp.overlays() if n != "triad"})


    def camera(vp):
        cam = vp.view.Camera()
        eye, ctr = cam.Eye(), cam.Center()
        return {"eye": [eye.X(), eye.Y(), eye.Z()], "center": [ctr.X(), ctr.Y(), ctr.Z()], "scale": cam.Scale()}


    def mouse(vp, kind, pos, button, buttons):
        p = QPointF(pos)
        app.sendEvent(vp, QMouseEvent(kind, p, p, button, buttons, Qt.KeyboardModifier.NoModifier))


    if mode == "close_after_load":
        w = make_window()
        load(w)
        ready = w.viewport.is_ready
        w.close()
        pump(100)
        del w
        emit({"ready": ready, "backend": backend})
        sys.exit(0)

    if mode == "sweep":
        w = make_window()
        load(w)
        pump(500)
        vp = w.viewport
        if not vp.is_ready:
            emit({"error": "viewport not ready"})
            os._exit(1)
        start_w = w.tree_dock.width()
        per = []
        for i in range(40):
            t = time.perf_counter()
            w.resizeDocks([w.tree_dock], [start_w + 5 * (i + 1)], Qt.Orientation.Horizontal)
            app.processEvents()
            per.append((time.perf_counter() - t) * 1000)
        pump(300)
        emit({"backend": vp.backend, "dock_w": [start_w, w.tree_dock.width()], "mean_ms": statistics.mean(per),
              "median_ms": statistics.median(per), "max_ms": max(per), "steps": per,
              "dpr": vp.devicePixelRatioF(), "vp_size": [vp.width(), vp.height()]})
        w.save_window_state = lambda: None
        w.close()
        os._exit(0)

    if mode == "reparent":
        host1 = QWidget()
        lay1 = QVBoxLayout(host1)
        vp = Viewport()
        lay1.addWidget(vp)
        host1.resize(900, 700)
        host1.show()
        pump(600)
        from pdm_viewer.model import load_step

        result = {"backend": vp.backend, "ready_before": vp.is_ready}
        vp.display_model(load_step(ASM))
        quiet(vp)
        vp.select(["0/0"])
        vp.hide(["0/2"])
        vp.set_section(SectionState(axis="X", position=25.0))
        vp.set_standard_view("front")
        pump(400)
        result["cam_before"] = camera(vp)
        result["shot_before"] = bool(vp.screenshot(out / "reparent_before.png"))
        host2 = QWidget()
        lay2 = QVBoxLayout(host2)
        host2.resize(900, 700)
        host2.show()
        pump(300)
        lay2.addWidget(vp)  # moves the viewport into another top-level window
        pump(1000)
        result["ready_after"] = vp.is_ready
        if vp.is_ready:
            result["cam_after"] = camera(vp)
            result["shot_after"] = bool(vp.screenshot(out / "reparent_after.png"))
        result["selected"] = vp.selected()
        result["hidden"] = sorted(vp.hidden())
        result["section"] = vp.section() is not None
        host1.close()
        host1.deleteLater()
        pump(300)
        result["ready_after_old_host_closed"] = vp.is_ready
        host2.close()
        pump(100)
        del vp
        host2.deleteLater()
        pump(200)
        emit(result)
        sys.exit(0)

    if mode == "states":
        w = make_window()
        load(w)
        vp = w.viewport
        result = {"backend": vp.backend, "ready": vp.is_ready, "vp_size": [vp.width(), vp.height()],
                  "dpr": vp.devicePixelRatioF()}
        if not vp.is_ready:
            emit(result)
            os._exit(1)
        origin = vp.mapTo(w, QPoint(0, 0))
        result["vp_origin"] = [origin.x(), origin.y()]

        def reset():
            quiet(vp)
            vp.show_all()
            vp.clear_selection()
            vp.set_section(None)
            vp.set_standard_view("isometric")
            pump(120)

        def snap(name, grab=False):
            pump(150)
            result[f"{name}_ok"] = bool(vp.screenshot(out / f"{backend}_{name}.png"))
            if grab:
                vp.grab().save(str(out / f"{backend}_{name}_vpgrab.png"))
                w.grab().save(str(out / f"{backend}_{name}_wingrab.png"))

        reset()
        snap("iso", grab=True)
        reset()
        vp.select(["0/0"])
        snap("selected")
        reset()
        vp.set_section(SectionState(axis="X", position=25.0, capping=True))
        snap("section")
        reset()
        vp.set_section(SectionState(axis="X", position=25.0, capping=False))
        snap("section_nocap")
        reset()
        vp.set_section(SectionState(axis="Z", position=12.0, capping=True))
        snap("section_z")
        reset()
        vp.hide(["0/1"])
        snap("hidden")
        reset()
        vp.select(["0/2"])
        vp.set_section(SectionState(axis="X", position=95.0, capping=True))
        vp.hide(["0/0"])
        snap("combo")

        # right-drag pan through the real event path
        reset()
        before = camera(vp)
        centre = QPoint(vp.width() // 2, vp.height() // 2)
        mouse(vp, QEvent.Type.MouseButtonPress, centre, Qt.MouseButton.RightButton, Qt.MouseButton.RightButton)
        result["drag_mode_during"] = vp.drag_mode
        for i in range(1, 11):
            mouse(vp, QEvent.Type.MouseMove, centre + QPoint(8 * i, 4 * i), Qt.MouseButton.NoButton,
                  Qt.MouseButton.RightButton)
            pump(20)
        mouse(vp, QEvent.Type.MouseButtonRelease, centre + QPoint(80, 40), Qt.MouseButton.RightButton,
              Qt.MouseButton.NoButton)
        result["drag_mode_after"] = vp.drag_mode
        result["pan_before"], result["pan_after"] = before, camera(vp)
        snap("after_pan")

        # right click without movement: camera and selection unchanged
        reset()
        vp.select(["0/0"])
        before = camera(vp)
        mouse(vp, QEvent.Type.MouseButtonPress, centre, Qt.MouseButton.RightButton, Qt.MouseButton.RightButton)
        mouse(vp, QEvent.Type.MouseButtonRelease, centre, Qt.MouseButton.RightButton, Qt.MouseButton.NoButton)
        pump(100)
        result["click_before"], result["click_after"] = before, camera(vp)
        result["click_selected"] = vp.selected()

        # middle drag rotates, wheel zooms (real picking + camera)
        reset()
        before = camera(vp)
        mouse(vp, QEvent.Type.MouseButtonPress, centre, Qt.MouseButton.MiddleButton, Qt.MouseButton.MiddleButton)
        for i in range(1, 6):
            mouse(vp, QEvent.Type.MouseMove, centre + QPoint(10 * i, 0), Qt.MouseButton.NoButton,
                  Qt.MouseButton.MiddleButton)
            pump(20)
        mouse(vp, QEvent.Type.MouseButtonRelease, centre + QPoint(50, 0), Qt.MouseButton.MiddleButton,
              Qt.MouseButton.NoButton)
        result["rotate_before"], result["rotate_after"] = before, camera(vp)

        # left click selects through real picking: find a point that hits a part, then click it
        reset()
        hit = ""
        for x in range(40, vp.width() - 40, 30):
            for y in range(40, vp.height() - 40, 30):
                hit = vp.pick(QPoint(x, y))
                if hit:
                    result["pick_pos"] = [x, y]
                    break
            if hit:
                break
        result["pick_hit"] = hit
        if hit:
            pos = QPoint(*result["pick_pos"])
            mouse(vp, QEvent.Type.MouseButtonPress, pos, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
            mouse(vp, QEvent.Type.MouseButtonRelease, pos, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)
            pump(100)
            result["left_click_selected"] = vp.selected()
        emit(result)
        w.save_window_state = lambda: None
        w.close()
        pump(100)
        del w
        sys.exit(0)
    '''
)


# ------------------------------------------------------------------ helpers
def _env(tmp: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("QT_QPA_PLATFORM", None)  # conftest forces offscreen for pytest; the children need a real window
    env.pop("PDM_VIEWER_VIEWPORT", None)
    env["PDM_VIEWER_CONFIG"] = str(tmp / "settings.json")
    env["LOCALAPPDATA"] = str(tmp / "localappdata")
    return env


def _python() -> str:
    return str(VENV_PYTHON if VENV_PYTHON.is_file() else Path(sys.executable))


@pytest.fixture(scope="module")
def rw(tmp_path_factory):
    """Scratch folder + worker script + helpers; skips the module without a desktop."""
    if os.environ.get("PDM_VIEWER_NO_REALWINDOW") == "1":
        pytest.skip("PDM_VIEWER_NO_REALWINDOW=1")
    if sys.platform != "win32":
        pytest.skip("real-window tests need Windows")
    base = tmp_path_factory.mktemp("realwindow")
    script = base / "worker.py"
    script.write_text(WORKER, encoding="utf-8")
    env = _env(base)

    def run_worker(mode: str, backend: str, timeout: int = 150) -> tuple[subprocess.CompletedProcess, dict]:
        outdir = base / f"{mode}_{backend}"
        proc = subprocess.run(
            [_python(), str(script), mode, backend, str(outdir), str(PROJECT_ROOT)],
            cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=timeout,
        )
        result_file = outdir / f"{mode}_{backend}.json"
        data = json.loads(result_file.read_text(encoding="utf-8")) if result_file.is_file() else {}
        data["_dir"] = str(outdir)
        return proc, data

    def run_main(*args: str, backend: str | None = None, timeout: int = 90) -> subprocess.CompletedProcess:
        cmd = [_python(), "-m", "pdm_viewer.main", *args]
        if backend:
            cmd += ["--viewport", backend]
        return subprocess.run(cmd, cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=timeout)

    class Rw:
        pass

    ns = Rw()
    ns.base, ns.run_worker, ns.run_main = base, run_worker, run_main
    probe, data = run_worker("probe", "gl", timeout=60)
    if probe.returncode != 0 or data.get("platform") != "windows" or not data.get("screens"):
        pytest.skip(f"no interactive Windows desktop (probe: rc={probe.returncode}, {data})")
    return ns


@pytest.fixture(scope="module")
def states(rw):
    """Run the states worker once per backend; returns {backend: result dict}."""
    out = {}
    for backend in BACKENDS:
        proc, data = rw.run_worker("states", backend)
        data["_rc"] = proc.returncode
        data["_stderr"] = proc.stderr[-2000:]
        out[backend] = data
    return out


def _img(path: str | Path) -> QImage:
    img = QImage(str(path))
    assert not img.isNull(), f"not a readable image: {path}"
    return img.convertToFormat(QImage.Format.Format_RGB888)


def _raw(img: QImage) -> bytes:
    """Pixel bytes without row padding."""
    raw = bytes(img.constBits())
    bpl, w, h = img.bytesPerLine(), img.width(), img.height()
    return b"".join(raw[y * bpl : y * bpl + w * 3] for y in range(h))


def diff_stats(a: QImage, b: QImage) -> tuple[int, float, float]:
    """(max channel diff, mean channel diff, fraction of pixels with a channel diff > 8)."""
    assert (a.width(), a.height()) == (b.width(), b.height()), (a.size(), b.size())
    ra, rb = _raw(a), _raw(b)
    if ra == rb:
        return 0, 0.0, 0.0
    try:
        import numpy as np
    except ImportError:  # sample every 5th pixel
        pa, pb = ra[::15], rb[::15]
        d = [abs(x - y) for x, y in zip(pa, pb)]
        return max(d), sum(d) / len(d), sum(1 for x in d if x > 8) / len(d)
    xa = np.frombuffer(ra, np.uint8).reshape(-1, 3).astype(np.int16)
    xb = np.frombuffer(rb, np.uint8).reshape(-1, 3).astype(np.int16)
    d = np.abs(xa - xb)
    return int(d.max()), float(d.mean()), float((d.max(axis=1) > 8).mean())


def count_pixels(img: QImage, pred, step: int = 4) -> int:
    """Number of sampled pixels (every ``step``-th in x and y) for which ``pred(r, g, b)`` holds."""
    n = 0
    for y in range(0, img.height(), step):
        for x in range(0, img.width(), step):
            c = img.pixel(x, y)
            if pred((c >> 16) & 255, (c >> 8) & 255, c & 255):
                n += 1
    return n


def is_amber(r, g, b):  # selection colour (1.0, 0.6, 0.1); lighter when lit head-on, never grey-red like the part
    return r > 200 and g - b > 40 and r - g > 30


def is_red_part(r, g, b):  # GB4-PRT-0001
    return r > 120 and r - g > 50 and r - b > 50 and not is_amber(r, g, b)


def is_blue_part(r, g, b):  # GB4-PRT-0002 cylinders
    return b > 120 and b - r > 70 and b - g > 30  # the background gradient is only ~40 bluer than red


def is_green_part(r, g, b):  # GB4-PRT-0003 plate
    return g > 100 and g - r > 25 and g - b > 15


def flat(cam: dict) -> list[float]:
    return [*cam["eye"], *cam["center"], cam["scale"]]


def png_ok(path: str | Path) -> QImage:
    data = Path(path).read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"{path} is not a PNG"
    img = QImage(str(path))
    assert not img.isNull() and img.width() > 200 and img.height() > 150
    return img


def _diag(states_for_backend: dict) -> str:
    return f"rc={states_for_backend.get('_rc')} stderr={states_for_backend.get('_stderr')}"


# ---------------------------------------------------------------- (a) benchmark
def test_dock_sweep_gl_under_60ms_per_step(rw):
    """40 x 5 px ``resizeDocks`` on the real MainWindow with asm_demo (native measured ~610 ms/step)."""
    attempts: list[float] = []
    detail: list[dict] = []
    for _ in range(SWEEP_ATTEMPTS):
        proc, data = rw.run_worker("sweep", "gl")
        assert proc.returncode == 0, proc.stderr[-2000:]
        assert data.get("backend") == "gl"
        assert data["dock_w"][1] > data["dock_w"][0], "the sweep did not actually widen the dock"
        attempts.append(data["mean_ms"])
        detail.append({k: round(data[k], 1) for k in ("mean_ms", "median_ms", "max_ms")})
        print(f"GL dock sweep: mean {data['mean_ms']:.1f} ms/step, median {data['median_ms']:.1f}, "
              f"max {data['max_ms']:.1f} (dpr {data['dpr']}, viewport {data['vp_size']})")
        if data["mean_ms"] < SWEEP_LIMIT_MS:
            break
    assert min(attempts) < SWEEP_LIMIT_MS, f"GL sweep means (ms/step) over {len(attempts)} attempts: {detail}"


# ------------------------------------------------------- (b) screenshot and grab
def test_gl_screenshot_png_valid(states):
    gl = states["gl"]
    assert gl.get("ready"), _diag(gl)
    assert gl["iso_ok"] is True
    img = png_ok(Path(gl["_dir"]) / "gl_iso.png")
    dpr = gl["dpr"]
    assert (img.width(), img.height()) == (round(gl["vp_size"][0] * dpr), round(gl["vp_size"][1] * dpr))


def test_gl_screenshot_shows_the_model_not_a_blank(states):
    gl = states["gl"]
    img = _img(Path(gl["_dir"]) / "gl_iso.png")
    assert count_pixels(img, is_red_part) > 500
    assert count_pixels(img, is_blue_part) > 500
    assert count_pixels(img, is_green_part) > 100
    # Background gradient: lighter at the top, darker at the bottom, not black.
    top = img.pixelColor(5, 5)
    bottom = img.pixelColor(5, img.height() - 80)
    assert top.lightness() > bottom.lightness() > 5


def test_gl_widget_grab_is_not_blank(states):
    gl = states["gl"]
    grab = _img(Path(gl["_dir"]) / "gl_iso_vpgrab.png")
    assert count_pixels(grab, is_red_part) > 500
    assert count_pixels(grab, is_blue_part) > 500
    mean = sum(grab.pixelColor(x, y).lightness() for x in range(0, grab.width(), 40) for y in range(0, grab.height(), 40))
    assert mean / ((grab.width() // 40 + 1) * (grab.height() // 40 + 1)) > 20


def test_gl_grab_equals_screenshot(states):
    gl = states["gl"]
    grab = _img(Path(gl["_dir"]) / "gl_iso_vpgrab.png")
    dump = _img(Path(gl["_dir"]) / "gl_iso.png")
    mx, mean, bad = diff_stats(grab, dump)
    print(f"GL grab vs GL Dump: max {mx}, mean {mean:.4f}, bad fraction {bad:.5f}")
    assert mean <= MAX_MEAN_DIFF and bad <= MAX_BAD_FRACTION


def test_gl_window_grab_contains_the_viewport(states):
    """``main_window.grab()`` (what --window-screenshot uses) shows the GL view without compositing."""
    gl = states["gl"]
    win = _img(Path(gl["_dir"]) / "gl_iso_wingrab.png")
    dpr = gl["dpr"]
    x, y = (round(v * dpr) for v in gl["vp_origin"])
    w, h = round(gl["vp_size"][0] * dpr), round(gl["vp_size"][1] * dpr)
    region = win.copy(x, y, w, h)
    assert count_pixels(region, is_red_part) > 500
    assert count_pixels(region, is_blue_part) > 500


# ------------------------------------------------------ (c) GL vs native pixels
@pytest.mark.parametrize("state", ["iso", "selected", "section", "section_nocap", "section_z", "hidden", "combo", "after_pan"])
def test_gl_dump_matches_native_dump(states, state):
    for backend in BACKENDS:
        assert states[backend].get("ready"), (backend, _diag(states[backend]))
        assert states[backend][f"{state}_ok"] is True, backend
    gl = _img(Path(states["gl"]["_dir"]) / f"gl_{state}.png")
    native = _img(Path(states["native"]["_dir"]) / f"native_{state}.png")
    mx, mean, bad = diff_stats(gl, native)
    print(f"GL vs native Dump [{state}]: max {mx}, mean {mean:.4f}, bad fraction {bad:.5f}")
    assert mean <= MAX_MEAN_DIFF, (state, mx, mean, bad)
    assert bad <= MAX_BAD_FRACTION, (state, mx, mean, bad)


def _gl(states, name) -> QImage:
    return _img(Path(states["gl"]["_dir"]) / f"gl_{name}.png")


def test_gl_selection_highlight_is_amber(states):
    iso, selected = _gl(states, "iso"), _gl(states, "selected")
    assert count_pixels(iso, is_amber) == 0
    assert count_pixels(selected, is_amber) > 3000  # the whole red box turns amber
    assert count_pixels(selected, is_red_part) < count_pixels(iso, is_red_part) // 4
    assert count_pixels(selected, is_blue_part) > 500  # other parts untouched


def test_gl_section_cuts_and_caps(states):
    iso, cut, nocap = _gl(states, "iso"), _gl(states, "section"), _gl(states, "section_nocap")
    # X = 25 removes both cylinders (x = 70 / 100) and half of the box.
    assert count_pixels(iso, is_blue_part) > 500
    assert count_pixels(cut, is_blue_part) < 50  # (the blue Z axis of the corner triad is a few pixels)
    assert count_pixels(cut, is_red_part) > 500
    assert count_pixels(cut, is_green_part) > 100  # the plate at y = 60 straddles x = 25 only partly: still there
    # Capping fills the cut face: with capping on the box shows a solid face where the open box shows its inside.
    mx, mean, bad = diff_stats(cut, nocap)
    print(f"section capped vs open: max {mx}, mean {mean:.4f}, bad fraction {bad:.5f}")
    # (the open box shows its inside with the same colour, so the difference is small but not zero)
    assert mx > 20 and bad > 0.00003, "capping on/off render identically: no cap is drawn"


def test_gl_z_section_shortens_parts_and_keeps_caps(states):
    iso, cut = _gl(states, "iso"), _gl(states, "section_z")
    # The cylinders (40 high) are cut at z = 12: their silhouette must shrink, but they are closed by caps.
    assert 0 < count_pixels(cut, is_blue_part) < count_pixels(iso, is_blue_part)


def test_gl_hidden_part_disappears(states):
    iso, hidden = _gl(states, "iso"), _gl(states, "hidden")
    blue_iso, blue_hidden = count_pixels(iso, is_blue_part), count_pixels(hidden, is_blue_part)
    assert 0.3 * blue_iso < blue_hidden < 0.7 * blue_iso  # one of the two cylinders is gone
    assert count_pixels(hidden, is_red_part) >= count_pixels(iso, is_red_part)  # the box is no longer occluded


def test_gl_combined_state(states):
    combo = _gl(states, "combo")
    assert count_pixels(combo, is_red_part) < 200  # the box is hidden (the triad's X axis is a few pixels)
    assert count_pixels(combo, is_amber) > 1000  # the selected cylinder at x = 100 (cut at 95) incl. its cap
    assert count_pixels(combo, is_blue_part) > 500  # the unselected cylinder at x = 70


# ------------------------------------------------------- (d) mouse in a real window
@pytest.mark.parametrize("backend", BACKENDS)
def test_right_drag_changes_the_camera(states, backend):
    s = states[backend]
    assert s.get("ready"), _diag(s)
    assert s["drag_mode_during"] == "pan"
    assert s["drag_mode_after"] == ""
    before, after = s["pan_before"], s["pan_after"]
    moved = max(abs(a - b) for a, b in zip(before["center"], after["center"]))
    assert moved > 1.0, (before, after)
    # A pan moves eye and centre together and keeps the zoom.
    assert after["scale"] == pytest.approx(before["scale"])
    shift_eye = [a - b for a, b in zip(after["eye"], before["eye"])]
    shift_ctr = [a - b for a, b in zip(after["center"], before["center"])]
    assert shift_eye == pytest.approx(shift_ctr, abs=1e-6)


def test_gl_pan_moves_the_picture_right_and_down(states):
    """The drag went +x/+y on screen, so the model moves that way in the dump."""
    before, after = _gl(states, "iso"), _gl(states, "after_pan")

    def centroid(img):
        xs = ys = n = 0
        for y in range(0, img.height(), 6):
            for x in range(0, img.width(), 6):
                c = img.pixel(x, y)
                if is_red_part((c >> 16) & 255, (c >> 8) & 255, c & 255):
                    xs, ys, n = xs + x, ys + y, n + 1
        return xs / n, ys / n

    (x0, y0), (x1, y1) = centroid(before), centroid(after)
    assert x1 - x0 > 50 and y1 - y0 > 20, ((x0, y0), (x1, y1))


@pytest.mark.parametrize("backend", BACKENDS)
def test_right_click_without_move_changes_nothing(states, backend):
    s = states[backend]
    assert flat(s["click_after"]) == pytest.approx(flat(s["click_before"]), abs=1e-9)
    assert s["click_selected"] == ["0/0"]


@pytest.mark.parametrize("backend", BACKENDS)
def test_middle_drag_rotates(states, backend):
    s = states[backend]
    b, a = s["rotate_before"], s["rotate_after"]
    assert max(abs(x - y) for x, y in zip(b["eye"], a["eye"])) > 1.0


@pytest.mark.parametrize("backend", BACKENDS)
def test_left_click_selects_through_real_picking(states, backend):
    s = states[backend]
    assert s.get("pick_hit"), "no part under any probe point"
    assert s["left_click_selected"] == [s["pick_hit"]]


@pytest.mark.parametrize("backend", BACKENDS)
def test_states_worker_exits_cleanly(states, backend):
    assert states[backend]["_rc"] == 0, _diag(states[backend])


# -------------------------------------------------------------- reparenting (GL)
def test_gl_viewport_survives_reparenting(rw):
    proc, data = rw.run_worker("reparent", "gl")
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert data["backend"] == "gl"
    assert data["ready_before"] is True
    assert data["shot_before"] is True
    assert data["ready_after"] is True, "viewport lost its OCCT view after moving to another top-level window"
    assert data["shot_after"] is True
    # camera, selection, hidden set and section survive
    b, a = data["cam_before"], data["cam_after"]
    assert a["eye"] == pytest.approx(b["eye"], abs=1e-3)
    assert a["center"] == pytest.approx(b["center"], abs=1e-3)
    assert data["selected"] == ["0/0"]
    assert data["hidden"] == ["0/2"]
    assert data["section"] is True
    assert data["ready_after_old_host_closed"] is True
    before = _img(Path(data["_dir"]) / "reparent_before.png")
    after = _img(Path(data["_dir"]) / "reparent_after.png")
    assert count_pixels(before, is_amber) > 500  # selected box, cut by the section plane
    mx, mean, bad = diff_stats(before, after)  # same camera, selection, hidden set and section: same picture
    print(f"reparent before vs after: max {mx}, mean {mean:.4f}, bad fraction {bad:.5f}")
    assert mean <= MAX_MEAN_DIFF and bad <= MAX_BAD_FRACTION


# ---------------------------------------------------- (e) command line, both backends
@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_smoke_with_file_exits_0(rw, backend):
    result = rw.run_main(str(ASM), "--smoke", "--repo", str(PROJECT_ROOT / "tests" / "fixtures"), backend=backend)
    assert result.returncode == 0, result.stderr[-2000:]


@pytest.mark.parametrize("backend", BACKENDS)
def test_cli_screenshot_and_window_screenshot(rw, backend, tmp_path):
    shot, win = tmp_path / "view.png", tmp_path / "window.png"
    result = rw.run_main(
        str(ASM), "--repo", str(PROJECT_ROOT / "tests" / "fixtures"),
        "--screenshot", str(shot), "--window-screenshot", str(win), backend=backend,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    png_ok(shot)
    view = _img(shot)
    assert count_pixels(view, is_red_part) > 500 and count_pixels(view, is_blue_part) > 500
    png_ok(win)
    window = _img(win)
    assert window.width() > view.width() // 2
    assert count_pixels(window, is_red_part) > 500, f"{backend}: the part is missing from the window grab"
    assert count_pixels(window, is_blue_part) > 500


def test_cli_smoke_without_file_exits_0(rw):
    result = rw.run_main("--smoke", backend="gl")
    assert result.returncode == 0, result.stderr[-2000:]


def test_cli_bad_file_exits_2(rw, tmp_path):
    bad = tmp_path / "bad.step"
    bad.write_text("not step", encoding="utf-8")
    result = rw.run_main(str(bad), "--smoke", backend="gl")
    assert result.returncode == 2, result.stderr[-2000:]


# ------------------------------------------------------ (f) close after a load
@pytest.mark.parametrize("backend", BACKENDS)
def test_close_window_after_load_exits_0(rw, backend):
    proc, data = rw.run_worker("close_after_load", backend)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert data.get("ready") is True
    assert data.get("backend") == backend
