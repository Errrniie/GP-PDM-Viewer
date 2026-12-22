"""Real-window checks of the reference planes and the Space-bar view selector (GL backend).

``tests/conftest.py`` forces ``QT_QPA_PLATFORM=offscreen`` for the pytest process, so every
scenario runs in a **subprocess with the variable removed** (same pattern as
``test_viewport_realwindow.py``): the worker script below is written to a scratch folder, drives a
real ``MainWindow`` and writes JSON + PNGs (``V3d_View.Dump``) that the tests then analyse. The
whole module is skipped when no interactive Windows desktop is available (probe subprocess) or
when ``PDM_VIEWER_NO_REALWINDOW=1``.

Only the GL backend is exercised. The native-HWND backend shares all the logic being tested here
(``ViewportBase``) and is covered by the offscreen suites. No native case is included: these
tests were written while a transient GPU-driver fault (cleared by a reboot) broke native
real-window resizes on the development machine.

Covered: reference planes visible as a tint (planes on vs off), never pickable (clicks pass
through), unclipped by a section while the part caps still render, Space shows the cube around
the model, hovering a face really picks it, clicking the TOP face turns the camera to
(0, 0, -1) within a second and hides the cube, opening the cube after Fit All moves the camera out so the cube surrounds the
whole model, Esc / Space restore the exact pre-open camera, a click outside the cube hides it,
restores the camera and does the normal click, a click on a part's screen position while the
cube is open does not change the selection, the corner view cube, and the dock-sweep speed with
every overlay on (< 60 ms/step).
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

SWEEP_LIMIT_MS = 60.0
SWEEP_ATTEMPTS = 3

WORKER = textwrap.dedent(
    r'''
    """Real-window worker. usage: worker.py MODE OUTDIR PROJECT_ROOT
    modes: probe | scene | sweep.   Writes OUTDIR/<mode>.json (and PNGs).
    """
    import json
    import math
    import os
    import statistics
    import sys
    import time
    from pathlib import Path

    mode, out, root = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
    sys.path.insert(0, str(root))
    out.mkdir(parents=True, exist_ok=True)
    ASM = root / "tests" / "fixtures" / "asm_demo.step"


    def emit(data):
        (out / f"{mode}.json").write_text(json.dumps(data, indent=1), encoding="utf-8")


    from PySide6.QtCore import QEvent, QPoint, QPointF, QSettings, Qt
    from PySide6.QtGui import QGuiApplication, QMouseEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    app = QApplication(sys.argv[:1])

    if mode == "probe":
        emit({"platform": QGuiApplication.platformName(), "screens": len(QGuiApplication.screens())})
        sys.exit(0)

    from pdm_viewer.viewer import SectionState, set_backend

    set_backend("gl")
    from pdm_viewer.ui.main_window import MainWindow
    from pdm_viewer.viewer.view_selector import owner_orientation, orientation_name


    def pump(ms):
        end = time.time() + ms / 1000
        while time.time() < end:
            app.processEvents()
            time.sleep(0.005)


    def make_window(theme=None):
        settings = QSettings(str(out / f"{mode}_qt.ini"), QSettings.Format.IniFormat)
        settings.clear()
        w = MainWindow(settings)
        w.show_error_dialogs = False
        w.resize(1400, 860)
        w.show()
        w.activateWindow()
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
        pump(700)


    def camera(vp):
        cam = vp.view.Camera()
        eye, ctr, d = cam.Eye(), cam.Center(), cam.Direction()
        return {"eye": [eye.X(), eye.Y(), eye.Z()], "center": [ctr.X(), ctr.Y(), ctr.Z()],
                "dir": [d.X(), d.Y(), d.Z()], "scale": cam.Scale()}


    def mouse(vp, kind, pos, button, buttons):
        p = QPointF(pos)
        app.sendEvent(vp, QMouseEvent(kind, p, p, button, buttons, Qt.KeyboardModifier.NoModifier))


    def click(vp, pos):
        mouse(vp, QEvent.Type.MouseButtonPress, pos, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton)
        mouse(vp, QEvent.Type.MouseButtonRelease, pos, Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton)


    def hover(vp, pos):
        mouse(vp, QEvent.Type.MouseMove, pos, Qt.MouseButton.NoButton, Qt.MouseButton.NoButton)
        pump(80)


    def project(vp, x, y, z):
        """World point -> widget (logical) pixel."""
        px, py = vp.view.Convert(float(x), float(y), float(z))
        dpr = vp.devicePixelRatioF()
        return QPoint(round(px / dpr), round(py / dpr))


    def pt(p):
        return [p.x(), p.y()]


    def cube_orientation_at(vp, pos):
        """Name of the view-cube part under ``pos`` (real picking), or None."""
        x, y = vp._px(pos)
        with vp._gl():
            vp.context.MoveTo(x, y, vp.view, False)
            owner = vp.context.DetectedOwner() if vp.context.HasDetected() else None
            name = owner_orientation(owner)
        return orientation_name(name) if name is not None else None


    def wait_idle(vp, timeout=3.0):
        """Pump events until the camera animation (open / restore / view change) has finished."""
        t0 = time.time()
        while vp.is_animating and time.time() - t0 < timeout:
            app.processEvents()
            time.sleep(0.005)
        pump(120)
        return time.time() - t0


    def key(vp, k):
        """Press ``k`` in the viewport, then wait (bounded, ~3 s) until no animation runs."""
        vp.setFocus()
        QTest.keyClick(vp, k)
        pump(40)
        wait_idle(vp)


    def cam_delta(a, b):
        """Largest absolute difference between two camera() dicts over eye / centre / dir / scale."""
        worst = abs(a["scale"] - b["scale"])
        for k in ("eye", "center", "dir"):
            worst = max(worst, max(abs(x - y) for x, y in zip(a[k], b[k])))
        return worst


    def cam_up(vp):
        u = vp.view.Camera().Up()
        return [u.X(), u.Y(), u.Z()]


    def full_camera(vp):
        c = camera(vp)
        c["up"] = cam_up(vp)
        return c


    def model_corners(vp):
        (x0, y0, z0), (x1, y1, z1) = vp.model.bounds
        return [(x, y, z) for x in (x0, x1) for y in (y0, y1) for z in (z0, z1)]


    def screen_rect(vp, pts):
        """Bounding rect of world points in widget (logical) pixels: (xmin, ymin, xmax, ymax)."""
        xs, ys = [], []
        for p in pts:
            q = project(vp, *p)
            xs.append(q.x())
            ys.append(q.y())
        return [min(xs), min(ys), max(xs), max(ys)]


    def selector_corners(vp):
        cube = vp._selector
        cx, cy, cz = cube.LocalTransformation().TranslationPart().Coord()
        half = cube.Size() / 2 + cube.BoxFacetExtension()
        return [(cx + sx * half, cy + sy * half, cz + sz * half) for sx in (-1, 1) for sy in (-1, 1) for sz in (-1, 1)]


    def reset(vp, **flags):
        base = {"planes": False, "origin": False, "triad": True, "view_cube": False}
        base.update(flags)
        vp.hide_view_selector()
        vp.set_overlays(base)
        vp.show_all()
        vp.clear_selection()
        vp.set_section(None)
        vp.set_standard_view("isometric")
        wait_idle(vp)


    def snap(vp, name):
        pump(200)
        ok = bool(vp.screenshot(out / f"{name}.png"))
        return ok


    if mode == "sweep":
        w = make_window()
        load(w)
        vp = w.viewport
        if not vp.is_ready:
            emit({"error": "viewport not ready"})
            os._exit(1)
        vp.set_overlays({"planes": True, "origin": True, "triad": True, "view_cube": True})
        pump(500)
        start_w = w.tree_dock.width()
        per = []
        for i in range(40):
            t = time.perf_counter()
            w.resizeDocks([w.tree_dock], [start_w + 5 * (i + 1)], Qt.Orientation.Horizontal)
            app.processEvents()
            per.append((time.perf_counter() - t) * 1000)
        pump(300)
        emit({"overlays": vp.overlays(), "dock_w": [start_w, w.tree_dock.width()], "mean_ms": statistics.mean(per),
              "median_ms": statistics.median(per), "max_ms": max(per), "steps": per,
              "dpr": vp.devicePixelRatioF(), "vp_size": [vp.width(), vp.height()]})
        w.save_window_state = lambda: None
        w.close()
        os._exit(0)

    if mode == "scene":
        w = make_window()
        load(w)
        vp = w.viewport
        res = {"ready": vp.is_ready, "dpr": vp.devicePixelRatioF(), "vp_size": [vp.width(), vp.height()]}
        if not vp.is_ready:
            emit(res)
            os._exit(1)
        res["defaults"] = vp.overlays()
        centre = QPoint(vp.width() // 2, vp.height() // 2)

        # ---- planes / origin / corner cube pictures (iso view)
        reset(vp)
        res["planes_off_ok"] = snap(vp, "planes_off")
        reset(vp, planes=True)
        res["planes_on_ok"] = snap(vp, "planes_on")
        reset(vp, origin=True)
        res["origin_on_ok"] = snap(vp, "origin_on")
        reset(vp, planes=True, origin=True, view_cube=True)
        res["all_on_ok"] = snap(vp, "all_on")
        reset(vp, view_cube=True)
        res["corner_cube_ok"] = snap(vp, "corner_cube")

        # ---- planes are never pickable: clicks / picks pass through to the parts behind
        reset(vp, planes=True)
        # a point on the Right plane (x = 54), in front of the red box seen from the iso eye
        box_centre = project(vp, 25, 15, 10)
        res["pick_box_through_planes"] = vp.pick(box_centre)
        # a point on the Front plane far away from every part
        res["pick_empty_plane_corner"] = vp.pick(project(vp, -12, 36, 38))
        click(vp, box_centre)
        pump(100)
        res["click_box_selected"] = vp.selected()
        vp.clear_selection()

        # ---- section with planes on: caps must still render, planes must not be clipped
        for name, flags, state in (
            ("section_planes_on", {"planes": True}, SectionState(axis="X", position=25.0, capping=True)),
            ("section_planes_off", {}, SectionState(axis="X", position=25.0, capping=True)),
            ("section_nocap_planes_on", {"planes": True}, SectionState(axis="X", position=25.0, capping=False)),
            ("section_z_planes_on", {"planes": True}, SectionState(axis="Z", position=12.0, capping=True)),
            ("section_z_planes_off", {}, SectionState(axis="Z", position=12.0, capping=True)),
            ("nosection_planes_on", {"planes": True}, None),
            ("nosection_planes_off", {}, None),
        ):
            reset(vp, **flags)
            vp.set_section(state)
            res[name + "_ok"] = snap(vp, name)

        # ---- Space shows the cube around the model
        reset(vp)
        res["cam_before_space"] = camera(vp)
        res["selector_before"] = vp.view_selector_visible()
        snap(vp, "before_selector")
        key(vp, Qt.Key.Key_Space)
        res["selector_after_space"] = vp.view_selector_visible()
        res["selector_action_checked"] = w.toolbar.view_selector_action.isChecked()
        res["selector_ok"] = snap(vp, "selector_shown")
        cube = vp._selector
        res["has_cube"] = cube is not None
        cx, cy, cz = cube.LocalTransformation().TranslationPart().Coord()
        side = cube.Size()
        res["cube_centre"], res["cube_side"] = [cx, cy, cz], side
        half = side / 2
        top_centre = project(vp, cx, cy, cz + half)
        res["top_face_screen"] = pt(top_centre)
        res["model_bounds"] = [list(b) for b in vp.model.bounds]
        # hover really picks the TOP face
        hover(vp, top_centre)
        res["hover_top_orientation"] = cube_orientation_at(vp, top_centre)
        res["hover_ok"] = snap(vp, "selector_hover_top")
        # other faces / a corner under real picking
        res["hover_front_orientation"] = cube_orientation_at(vp, project(vp, cx, cy - half, cz))
        res["hover_right_orientation"] = cube_orientation_at(vp, project(vp, cx + half, cy, cz))
        res["hover_corner_orientation"] = cube_orientation_at(vp, project(vp, cx + half, cy - half, cz + half))
        res["hover_outside_orientation"] = cube_orientation_at(vp, QPoint(8, 8))
        # parts are not hover-able while the selector is open
        res["pick_part_while_open"] = vp.pick(project(vp, 25, 15, 10))
        # parts that stick out of the cube (the cube is capped to the view size)
        outside = []
        for nid, (px, py, pz) in {"0/0": (25, 15, 10), "0/1": (70, 0, 20), "0/2": (100, 0, 20)}.items():
            p = project(vp, px, py, pz)
            outside.append({"node": nid, "pos": pt(p), "cube": cube_orientation_at(vp, p)})
        res["part_points"] = outside
        # click TOP
        sel_before = vp.selected()
        clicked = []
        vp.part_clicked.connect(clicked.append)
        t0 = time.time()
        click(vp, top_centre)
        res["after_click_visible"] = vp.view_selector_visible()
        res["after_click_animating"] = vp.is_animating
        res["top_anim_s"] = wait_idle(vp)
        res["top_total_s"] = time.time() - t0
        res["cam_after_top"] = camera(vp)
        res["selected_after_top"] = vp.selected()
        res["part_clicked_after_top"] = list(clicked)
        res["selector_action_checked_after"] = w.toolbar.view_selector_action.isChecked()
        res["top_ok"] = snap(vp, "after_top")
        vp.part_clicked.disconnect(clicked.append)

        # ---- Space again / Esc: the camera animates back to exactly where it was
        reset(vp)
        before = full_camera(vp)
        key(vp, Qt.Key.Key_Space)
        shown = vp.view_selector_visible()
        res["space_open_cam_moved"] = cam_delta(before, full_camera(vp))
        key(vp, Qt.Key.Key_Space)
        res["space_twice"] = {"shown": shown, "after": vp.view_selector_visible(), "animating": vp.is_animating,
                              "cam_before": before, "cam_after": full_camera(vp),
                              "delta": cam_delta(before, full_camera(vp))}
        before = full_camera(vp)
        vp.select(["0/0"])
        key(vp, Qt.Key.Key_Space)
        key(vp, Qt.Key.Key_Escape)
        res["space_esc"] = {"after": vp.view_selector_visible(), "animating": vp.is_animating,
                            "cam_before": before, "cam_after": full_camera(vp),
                            "delta": cam_delta(before, full_camera(vp)), "selected": vp.selected()}
        key(vp, Qt.Key.Key_Escape)  # selector hidden now: Esc is Clear Selection
        res["esc_clears_selection"] = vp.selected()

        # ---- restore from a non-default camera (zoomed in on a corner of the model, other view)
        reset(vp)
        vp.set_standard_view("front")
        wait_idle(vp)
        vp.view.SetScale(vp.view.Scale() * 2.5)  # zoomed in
        vp.view.Pan(40, -25)
        pump(100)
        before = full_camera(vp)
        key(vp, Qt.Key.Key_Space)
        res["restore_custom_opened"] = cam_delta(before, full_camera(vp))
        key(vp, Qt.Key.Key_Escape)
        res["restore_custom"] = {"after": vp.view_selector_visible(), "delta": cam_delta(before, full_camera(vp)),
                                 "up_delta": max(abs(a - b) for a, b in zip(before["up"], cam_up(vp)))}

        # ---- click outside the cube hides it, does the normal click, and the camera returns
        reset(vp)
        vp.select(["0/0"])
        before = full_camera(vp)
        key(vp, Qt.Key.Key_Space)
        clicked = []
        vp.part_clicked.connect(clicked.append)
        click(vp, QPoint(10, 10))
        animating_right_after = vp.is_animating
        visible_right_after = vp.view_selector_visible()
        res["click_outside_idle_s"] = wait_idle(vp)
        res["click_outside_empty"] = {"visible": visible_right_after, "animating_right_after": animating_right_after,
                                      "animating": vp.is_animating,
                                      "selected": vp.selected(), "clicked": list(clicked),
                                      "cam_before": before, "cam_after": full_camera(vp),
                                      "delta": cam_delta(before, full_camera(vp))}
        vp.part_clicked.disconnect(clicked.append)

        # ---- Fit All, then Space: the cube surrounds the whole model and fits the viewport
        reset(vp)
        vp.fit_all()
        wait_idle(vp)
        pre = full_camera(vp)
        vp_w, vp_h = vp.width(), vp.height()
        model_pre = screen_rect(vp, model_corners(vp))
        key(vp, Qt.Key.Key_Space)
        res["fit_selector"] = {"visible": vp.view_selector_visible(), "viewport": [vp_w, vp_h],
                               "model_rect_before": model_pre,
                               "model_rect": screen_rect(vp, model_corners(vp)),
                               "cube_rect": screen_rect(vp, selector_corners(vp)),
                               "cube_side": vp._selector.Size(),
                               "model_extent": max(b - a for a, b in zip(*vp.model.bounds)),
                               "cam_delta": cam_delta(pre, full_camera(vp))}
        res["fit_selector_ok"] = snap(vp, "selector_after_fitall")
        key(vp, Qt.Key.Key_Escape)
        res["fit_restored"] = {"visible": vp.view_selector_visible(), "delta": cam_delta(pre, full_camera(vp))}
        res["fit_restored_ok"] = snap(vp, "selector_after_esc")
        snap(vp, "fitall_reference")

        # ---- face click goes to the face view, not back to the pre-open camera
        reset(vp)
        vp.fit_all()
        wait_idle(vp)
        pre = full_camera(vp)
        key(vp, Qt.Key.Key_Space)
        cx, cy, cz = vp._selector.LocalTransformation().TranslationPart().Coord()
        front_pos = project(vp, cx, cy - vp._selector.Size() / 2, cz)
        res["face_click_orientation"] = cube_orientation_at(vp, front_pos)
        click(vp, front_pos)
        wait_idle(vp)
        res["face_click"] = {"visible": vp.view_selector_visible(), "dir": camera(vp)["dir"],
                             "delta_from_pre": cam_delta(pre, full_camera(vp))}

        # a part that lies outside the cube silhouette (if any): the click selects it
        reset(vp)
        key(vp, Qt.Key.Key_Space)
        free = [p for p in res["part_points"] if p["cube"] is None]
        res["free_part_points"] = free
        if free:
            target = free[0]
            clicked = []
            vp.part_clicked.connect(clicked.append)
            vp.clear_selection()
            click(vp, QPoint(*target["pos"]))
            pump(300)
            res["click_outside_part"] = {"node": target["node"], "visible": vp.view_selector_visible(),
                                         "selected": vp.selected(), "clicked": list(clicked)}
            vp.part_clicked.disconnect(clicked.append)

        # ---- a click on a part's screen position while the cube is open picks the cube, not the part
        reset(vp)
        vp.select(["0/1"])
        key(vp, Qt.Key.Key_Space)
        cx, cy, cz = vp._selector.LocalTransformation().TranslationPart().Coord()
        inside_pos = project(vp, cx, cy, cz)  # the model centre, covered by the translucent cube
        res["inside_cube_orientation"] = cube_orientation_at(vp, inside_pos)
        before = camera(vp)
        clicked = []
        vp.part_clicked.connect(clicked.append)
        click(vp, inside_pos)
        res["part_click_while_open"] = {"visible": vp.view_selector_visible(), "animating": vp.is_animating,
                                        "selected": vp.selected(), "clicked": list(clicked)}
        wait_idle(vp)
        res["part_click_while_open"]["cam_before"] = before
        res["part_click_while_open"]["cam_after"] = camera(vp)
        vp.part_clicked.disconnect(clicked.append)

        # ---- the parts are pickable again after the selector closed
        reset(vp, planes=True)
        key(vp, Qt.Key.Key_Space)
        key(vp, Qt.Key.Key_Space)
        res["pick_after_close"] = vp.pick(project(vp, 25, 15, 10))

        # ---- corner view cube: find a pickable spot in the upper-right corner and click it
        reset(vp, view_cube=True)
        found = None
        step = 6
        for y in range(2, 160, step):
            for x in range(vp.width() - 160, vp.width() - 2, step):
                name = cube_orientation_at(vp, QPoint(x, y))
                if name:
                    found = {"pos": [x, y], "orientation": name}
                    break
            if found:
                break
        res["corner_cube_hit"] = found
        if found:
            before = camera(vp)
            vp.select(["0/1"])
            click(vp, QPoint(*found["pos"]))
            res["corner_click_animating"] = vp.is_animating
            wait_idle(vp)
            res["corner_click"] = {"cam_before": before, "cam_after": camera(vp), "selected": vp.selected(),
                                   "selector_visible": vp.view_selector_visible()}
            snap(vp, "after_corner_click")

        # ---- theme screenshots of the whole window (light and dark)
        from pdm_viewer.ui.theme import apply_theme

        for theme in ("dark", "light"):
            apply_theme(app, theme)
            reset(vp, planes=True, view_cube=True)
            pump(300)
            w.grab().save(str(out / f"window_{theme}.png"))
            vp.set_overlays({"planes": True, "origin": False, "triad": True, "view_cube": False})
            key(vp, Qt.Key.Key_Space)
            w.grab().save(str(out / f"window_{theme}_selector.png"))
            vp.hide_view_selector()

        emit(res)
        w.save_window_state = lambda: None
        w.close()
        pump(100)
        os._exit(0)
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
    """Scratch folder + worker script + runner; skips the module without a desktop."""
    if os.environ.get("PDM_VIEWER_NO_REALWINDOW") == "1":
        pytest.skip("PDM_VIEWER_NO_REALWINDOW=1")
    if sys.platform != "win32":
        pytest.skip("real-window tests need Windows")
    base = tmp_path_factory.mktemp("overlays_realwindow")
    script = base / "worker.py"
    script.write_text(WORKER, encoding="utf-8")
    env = _env(base)

    def run_worker(mode: str, timeout: int = 240) -> tuple[subprocess.CompletedProcess, dict]:
        outdir = base / mode
        proc = subprocess.run(
            [_python(), str(script), mode, str(outdir), str(PROJECT_ROOT)],
            cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=timeout,
        )
        result_file = outdir / f"{mode}.json"
        data = json.loads(result_file.read_text(encoding="utf-8")) if result_file.is_file() else {}
        data["_dir"] = str(outdir)
        data["_rc"] = proc.returncode
        data["_stderr"] = proc.stderr[-2000:]
        return proc, data

    class Rw:
        pass

    ns = Rw()
    ns.base, ns.run_worker = base, run_worker
    probe, data = run_worker("probe", timeout=60)
    if probe.returncode != 0 or data.get("platform") != "windows" or not data.get("screens"):
        pytest.skip(f"no interactive Windows desktop (probe: rc={probe.returncode}, {data})")
    return ns


@pytest.fixture(scope="module")
def scene(rw):
    """Run the scene worker once; returns its result dict (plus ``_dir``, ``_rc``, ``_stderr``)."""
    _, data = rw.run_worker("scene")
    return data


def diag(data: dict) -> str:
    return f"rc={data.get('_rc')} stderr={data.get('_stderr')}"


def _rgb(path: str | Path) -> QImage:
    img = QImage(str(path))
    assert not img.isNull(), f"not a readable image: {path}"
    return img.convertToFormat(QImage.Format.Format_RGB888)


def _raw(img: QImage) -> bytes:
    raw = bytes(img.constBits())
    bpl, w, h = img.bytesPerLine(), img.width(), img.height()
    return b"".join(raw[y * bpl : y * bpl + w * 3] for y in range(h))


def shot(data: dict, name: str) -> QImage:
    return _rgb(Path(data["_dir"]) / f"{name}.png")


def samples(img: QImage, step: int = 4) -> list[tuple[int, int, int]]:
    """Every ``step``-th pixel in x and y as (r, g, b)."""
    raw, w, h = _raw(img), img.width(), img.height()
    out = []
    for y in range(0, h, step):
        row = y * w * 3
        for x in range(0, w, step):
            i = row + x * 3
            out.append((raw[i], raw[i + 1], raw[i + 2]))
    return out


def diffs(a: QImage, b: QImage, step: int = 4) -> list[tuple[int, int, int]]:
    assert (a.width(), a.height()) == (b.width(), b.height())
    return [(p[0] - q[0], p[1] - q[1], p[2] - q[2]) for p, q in zip(samples(a, step), samples(b, step))]


def changed_fraction(a: QImage, b: QImage, threshold: int = 3) -> float:
    d = diffs(a, b)
    return sum(1 for p in d if max(abs(c) for c in p) >= threshold) / len(d)


def count(img: QImage, pred, step: int = 4) -> int:
    return sum(1 for p in samples(img, step) if pred(*p))


def is_amber(r, g, b):
    return r > 200 and g - b > 40 and r - g > 30


def is_red_part(r, g, b):  # GB4-PRT-0001
    return r > 120 and r - g > 50 and r - b > 50 and not is_amber(r, g, b)


def is_blue_part(r, g, b):  # GB4-PRT-0002 cylinders
    return b > 120 and b - r > 70 and b - g > 30


def is_green_part(r, g, b):  # GB4-PRT-0003 plate
    return g > 100 and g - r > 25 and g - b > 15


def _vec(a, b):
    return [x - y for x, y in zip(a, b)]


# ---------------------------------------------------------------- the worker ran
def test_scene_worker_ran_cleanly(scene):
    assert scene.get("ready") is True, diag(scene)
    assert scene["_rc"] == 0, diag(scene)
    assert scene["defaults"] == {"planes": True, "origin": False, "triad": True, "view_cube": False}


# ------------------------------------------------------------------- the planes
def test_planes_are_visible_as_a_tint(scene):
    off, on = shot(scene, "planes_off"), shot(scene, "planes_on")
    assert scene["planes_off_ok"] and scene["planes_on_ok"]
    d = diffs(on, off)
    changed = [p for p in d if max(abs(c) for c in p) >= 3]
    fraction = len(changed) / len(d)
    print(f"planes on vs off: {fraction:.3%} of sampled pixels changed")
    assert fraction > 0.02, "turning the planes on changed (almost) nothing in the picture"
    assert fraction < 0.60, "the planes cover the whole view (too overwhelming)"
    # translucent: they only ever add a faint tint, they never paint opaque colour over the scene
    strengths = sorted(max(abs(c) for c in p) for p in changed)
    assert strengths[int(len(strengths) * 0.95)] < 90  # (only thin outlines and labels are brighter)


def test_planes_carry_the_three_tints(scene):
    d = diffs(shot(scene, "planes_on"), shot(scene, "planes_off"))
    blue = sum(1 for dr, dg, db in d if db - max(dr, dg) >= 3)  # Front plane
    green = sum(1 for dr, dg, db in d if dg - max(dr, db) >= 3)  # Top plane
    red = sum(1 for dr, dg, db in d if dr - max(dg, db) >= 3)  # Right plane
    print(f"tint pixels: blue {blue}, green {green}, red {red} (of {len(d)})")
    assert blue > 200 and green > 200 and red > 200


def test_planes_off_means_no_tint(scene):
    off, nosec = shot(scene, "planes_off"), shot(scene, "nosection_planes_off")
    assert changed_fraction(off, nosec) < 0.002  # same state rendered twice: identical picture


def test_planes_do_not_hide_the_parts(scene):
    off, on = shot(scene, "planes_off"), shot(scene, "planes_on")
    for pred, minimum in ((is_red_part, 500), (is_blue_part, 500), (is_green_part, 100)):
        assert count(off, pred) > minimum
        assert count(on, pred) > 0.5 * count(off, pred), pred.__name__  # tinted, not hidden


def test_origin_triad_draws_something_small(scene):
    off, origin = shot(scene, "planes_off"), shot(scene, "origin_on")
    fraction = changed_fraction(origin, off)
    print(f"origin on vs off: {fraction:.3%}")
    assert 0.0003 < fraction < 0.05


def test_corner_cube_draws_in_the_upper_right(scene):
    off, cube = shot(scene, "planes_off"), shot(scene, "corner_cube")
    d = diffs(cube, off)
    w = off.width() // 4
    h = off.height() // 4
    changed_upper_right = sum(
        1 for i, p in enumerate(d) if max(abs(c) for c in p) >= 3 and (i % w) > 0.8 * w and (i // w) < 0.25 * h
    )
    assert changed_upper_right > 200
    assert changed_fraction(cube, off) < 0.05  # a small cube, not a veil


def test_corner_cube_size_follows_the_device_pixel_ratio(scene):
    """Step D polish: a 70 logical-px cube is 70 x dpr device px. Measured on the screenshot (device
    pixels): the changed region in the upper-right is about that big, not a tiny 70-device-px cube."""
    off, cube = shot(scene, "planes_off"), shot(scene, "corner_cube")
    dpr = scene["dpr"]
    w, h = off.width(), off.height()
    xs, ys = [], []
    for y in range(0, h // 2, 2):
        for x in range(w // 2, w, 2):
            a, b = off.pixelColor(x, y), cube.pixelColor(x, y)
            if max(abs(a.red() - b.red()), abs(a.green() - b.green()), abs(a.blue() - b.blue())) >= 6:
                xs.append(x)
                ys.append(y)
    assert xs, "no corner cube pixels found"
    width, height = max(xs) - min(xs), max(ys) - min(ys)
    print(f"dpr {dpr}: corner cube covers {width} x {height} device px (logical size 70 -> {70 * dpr:.0f} expected)")
    assert width >= 0.7 * 70 * dpr and height >= 0.7 * 70 * dpr
    assert width <= 3.0 * 70 * dpr and height <= 3.0 * 70 * dpr
    assert max(xs) > w - 2.5 * 70 * dpr and min(ys) < 2.5 * 70 * dpr  # it sits in the upper-right corner


def test_planes_are_never_pickable_in_a_real_view(scene):
    assert scene["pick_box_through_planes"] == "0/0"  # the Right plane lies in front of the box: clicks pass
    assert scene["pick_empty_plane_corner"] == ""  # a point on a plane only picks nothing
    assert scene["click_box_selected"] == ["0/0"]


# ------------------------------------------------------- section with planes on
def test_section_with_planes_still_shows_capped_faces(scene):
    cut, nocap = shot(scene, "section_planes_on"), shot(scene, "section_nocap_planes_on")
    assert count(cut, is_red_part) > 500
    # capping on vs off differs in the cut face although the planes are on
    assert changed_fraction(cut, nocap, threshold=12) > 0.0002, "no cap is drawn when the planes are on"


def test_section_caps_are_the_same_with_planes_on_and_off(scene):
    on, off = shot(scene, "section_planes_on"), shot(scene, "section_planes_off")
    for pred in (is_red_part, is_green_part):
        assert count(on, pred) > 0.4 * count(off, pred), pred.__name__  # the tint shifts hues a little
    # the cut part colours are not tinted into something else: the red cap keeps being red
    assert count(on, is_red_part) > 500


def test_z_section_with_planes_keeps_closed_cylinders(scene):
    on, off = shot(scene, "section_z_planes_on"), shot(scene, "section_z_planes_off")
    assert count(off, is_blue_part) > 100
    assert count(on, is_blue_part) > 0.2 * count(off, is_blue_part)  # the teal tint shifts the hue


def test_planes_are_not_clipped_by_the_section(scene):
    """X = 25 keeps x < 25, but the Front / Top planes reach x = 124: their tint must remain."""
    plain = changed_fraction(shot(scene, "nosection_planes_on"), shot(scene, "nosection_planes_off"))
    cut = changed_fraction(shot(scene, "section_planes_on"), shot(scene, "section_planes_off"))
    print(f"plane tint, no section: {plain:.3%}; section X=25: {cut:.3%}")
    assert plain > 0.02
    assert cut > 0.6 * plain, "the planes seem to be clipped by the section plane"


# ----------------------------------------------------------------- view selector
def test_space_shows_the_cube_around_the_model(scene):
    assert scene["selector_before"] is False
    assert scene["selector_after_space"] is True
    assert scene["selector_action_checked"] is True
    assert scene["has_cube"] is True
    before, shown = shot(scene, "before_selector"), shot(scene, "selector_shown")
    fraction = changed_fraction(shown, before)
    print(f"selector shown vs hidden: {fraction:.3%}")
    assert fraction > 0.03, "the selector cube is not visible"
    # the cube is centred on the model and wraps its largest extent
    (x0, y0, z0), (x1, y1, z1) = scene["model_bounds"]
    cx, cy, cz = scene["cube_centre"]
    assert cx == pytest.approx((x0 + x1) / 2, abs=0.5)
    assert cy == pytest.approx((y0 + y1) / 2, abs=0.5)
    assert cz == pytest.approx((z0 + z1) / 2, abs=0.5)
    assert scene["cube_side"] > 0.3 * max(x1 - x0, y1 - y0, z1 - z0)


def test_selector_cube_stays_inside_the_view(scene):
    x, y = scene["top_face_screen"]
    w, h = scene["vp_size"]
    assert 0 < x < w and 0 < y < h


def test_after_fit_all_the_open_selector_surrounds_the_whole_model(scene):
    f = scene["fit_selector"]
    assert f["visible"] is True
    w, h = f["viewport"]
    mx0, my0, mx1, my1 = f["model_rect"]
    cx0, cy0, cx1, cy1 = f["cube_rect"]
    print(f"model rect {f['model_rect']}, cube rect {f['cube_rect']}, viewport {w}x{h}, "
          f"cube side {f['cube_side']:.1f} vs model extent {f['model_extent']:.1f}")
    # cube side >= the model's largest extent (the cube is never capped smaller than the model)
    assert f["cube_side"] >= f["model_extent"]
    # the model's projected bounding box lies inside the cube's projected silhouette (its bbox)
    assert cx0 <= mx0 and cy0 <= my0 and mx1 <= cx1 and my1 <= cy1
    # ... and the whole cube is inside the viewport
    assert 0 <= cx0 and 0 <= cy0 and cx1 <= w and cy1 <= h


def test_fit_all_then_space_moves_the_camera_out_and_esc_returns(scene):
    f = scene["fit_selector"]
    assert f["cam_delta"] > 1.0, "after Fit All the cube did not fit, yet the camera did not move out"
    # the model got smaller on screen while the selector was open
    mw = f["model_rect"][2] - f["model_rect"][0]
    mw0 = f["model_rect_before"][2] - f["model_rect_before"][0]
    assert mw < mw0
    r = scene["fit_restored"]
    assert r["visible"] is False and r["delta"] < CAM_TOL


def test_selector_screenshots_after_fit_all_and_esc(scene):
    opened, restored, ref = (shot(scene, n) for n in ("selector_after_fitall", "selector_after_esc", "fitall_reference"))
    assert scene["fit_selector_ok"] and scene["fit_restored_ok"]
    assert changed_fraction(opened, ref) > 0.03  # the cube is drawn and the model is smaller
    assert changed_fraction(restored, ref) < 0.002  # Esc: the very same picture as before opening


def test_face_click_goes_to_the_face_view_not_back_to_the_old_camera(scene):
    assert scene["face_click_orientation"] == "V3d_Yneg"
    c = scene["face_click"]
    assert c["visible"] is False
    assert c["dir"] == pytest.approx([0, 1, 0], abs=0.02)  # FRONT looks along +Y
    assert c["delta_from_pre"] > 0.5  # the camera did not return to the pre-open iso view


def test_hovering_faces_picks_them_through_real_picking(scene):
    assert scene["hover_top_orientation"] == "V3d_Zpos"
    assert scene["hover_front_orientation"] == "V3d_Yneg"
    assert scene["hover_right_orientation"] == "V3d_Xpos"
    assert scene["hover_corner_orientation"] == "V3d_XposYnegZpos"  # the iso corner
    assert scene["hover_outside_orientation"] is None


def test_hover_highlights_the_face(scene):
    plain, hover = shot(scene, "selector_shown"), shot(scene, "selector_hover_top")
    fraction = changed_fraction(hover, plain, threshold=6)
    print(f"selector hover highlight: {fraction:.3%} of pixels")
    assert fraction > 0.0005, "hovering the TOP face did not change the picture"


def test_parts_are_not_pickable_while_the_selector_is_open(scene):
    assert scene["pick_part_while_open"] == ""
    assert scene["pick_after_close"] == "0/0"  # and they are again once it is closed


def test_clicking_the_top_face_turns_the_camera_to_the_top_view_within_a_second(scene):
    assert scene["after_click_visible"] is False  # hides at once
    assert scene["after_click_animating"] is True  # and animates (timer driven)
    assert scene["top_anim_s"] < 1.0 and scene["top_total_s"] < 1.5
    d = scene["cam_after_top"]["dir"]
    assert d == pytest.approx([0, 0, -1], abs=0.02)
    assert scene["selected_after_top"] == []
    assert scene["part_clicked_after_top"] == []  # the click belonged to the cube
    assert scene["selector_action_checked_after"] is False


def test_after_the_top_click_the_picture_is_the_top_view_and_cube_is_gone(scene):
    top = shot(scene, "after_top")
    assert count(top, is_red_part) > 500 and count(top, is_blue_part) > 100
    shown = shot(scene, "selector_shown")
    assert changed_fraction(top, shown) > 0.05  # a different picture


CAM_TOL = 1e-6  # the restore animation ends on the saved camera itself: exact up to float noise


def test_space_twice_and_esc_restore_the_exact_pre_open_camera(scene):
    """Step D polish: opening animates the camera out, dismissing animates it back. Sampled only
    after the animation finished (the worker waits for ``is_animating`` to be False)."""
    assert scene["space_open_cam_moved"] > 1.0, "opening the selector did not move the camera at all"
    st = scene["space_twice"]
    assert st["shown"] is True and st["after"] is False and st["animating"] is False
    assert st["delta"] < CAM_TOL, st
    assert st["cam_after"]["eye"] == pytest.approx(st["cam_before"]["eye"], abs=CAM_TOL)
    assert st["cam_after"]["center"] == pytest.approx(st["cam_before"]["center"], abs=CAM_TOL)
    assert st["cam_after"]["up"] == pytest.approx(st["cam_before"]["up"], abs=CAM_TOL)
    assert st["cam_after"]["scale"] == pytest.approx(st["cam_before"]["scale"], abs=CAM_TOL)
    se = scene["space_esc"]
    assert se["after"] is False and se["animating"] is False
    assert se["delta"] < CAM_TOL, se
    assert se["cam_after"]["up"] == pytest.approx(se["cam_before"]["up"], abs=CAM_TOL)
    assert se["selected"] == ["0/0"]  # the first Esc closed the selector only
    assert scene["esc_clears_selection"] == []  # the next Esc is Clear Selection


def test_esc_restores_a_zoomed_and_panned_camera_too(scene):
    assert scene["restore_custom_opened"] > 1.0
    c = scene["restore_custom"]
    assert c["after"] is False
    assert c["delta"] < CAM_TOL, c
    assert c["up_delta"] < CAM_TOL


def test_click_outside_the_cube_hides_it_does_the_normal_click_and_restores_the_camera(scene):
    c = scene["click_outside_empty"]
    assert c["visible"] is False  # hides at once
    assert c["animating_right_after"] is True  # the camera is on its way back (timer driven) ...
    assert scene["click_outside_idle_s"] < 1.5 and c["animating"] is False  # ... and the animation ends
    assert c["clicked"] == [""]  # a normal click on empty space ...
    assert c["selected"] == []  # ... clears the selection
    assert c["delta"] < CAM_TOL, c  # back at the pre-open camera


def test_click_on_a_part_outside_the_cube_selects_it(scene):
    if "click_outside_part" not in scene:
        pytest.skip(f"every part lies under the cube in this view: {scene.get('part_points')}")
    c = scene["click_outside_part"]
    assert c["visible"] is False
    assert c["clicked"] == [c["node"]] and c["selected"] == [c["node"]]


def test_part_click_through_the_cube_does_not_change_the_selection(scene):
    assert scene["inside_cube_orientation"] is not None  # the ray from the model centre hits the cube first
    c = scene["part_click_while_open"]
    assert c["selected"] == ["0/1"]  # the earlier selection is untouched (not replaced, not cleared)
    assert c["clicked"] == []
    assert c["visible"] is False and c["animating"] is True  # the click picked a cube face and the view moves


def test_corner_view_cube_click_changes_the_view(scene):
    assert scene["corner_cube_hit"], "the corner view cube is not pickable anywhere in the upper-right corner"
    c = scene["corner_click"]
    assert c["selected"] == ["0/1"]
    assert c["selector_visible"] is False
    moved = max(abs(a - b) for a, b in zip(c["cam_after"]["eye"], c["cam_before"]["eye"]))
    assert moved > 1.0 or c["cam_after"]["dir"] != pytest.approx(c["cam_before"]["dir"], abs=0.01)


def test_window_screenshots_exist_for_both_themes(scene):
    for theme in ("dark", "light"):
        for suffix in ("", "_selector"):
            img = QImage(str(Path(scene["_dir"]) / f"window_{theme}{suffix}.png"))
            assert not img.isNull() and img.width() > 800


# --------------------------------------------------------------- dock-sweep speed
def test_dock_sweep_with_planes_and_every_overlay_under_60ms_per_step(rw):
    attempts: list[float] = []
    detail: list[dict] = []
    for _ in range(SWEEP_ATTEMPTS):
        proc, data = rw.run_worker("sweep")
        assert proc.returncode == 0, proc.stderr[-2000:]
        assert data["overlays"] == {"planes": True, "origin": True, "triad": True, "view_cube": True}
        assert data["dock_w"][1] > data["dock_w"][0], "the sweep did not actually widen the dock"
        attempts.append(data["mean_ms"])
        detail.append({k: round(data[k], 1) for k in ("mean_ms", "median_ms", "max_ms")})
        print(f"GL dock sweep with all overlays: mean {data['mean_ms']:.1f} ms/step, median {data['median_ms']:.1f}, "
              f"max {data['max_ms']:.1f} (dpr {data['dpr']}, viewport {data['vp_size']})")
        if data["mean_ms"] < SWEEP_LIMIT_MS:
            break
    assert min(attempts) < SWEEP_LIMIT_MS, f"GL sweep means (ms/step) over {len(attempts)} attempts: {detail}"
