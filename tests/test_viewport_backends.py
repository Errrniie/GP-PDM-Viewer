"""Viewport backends: facade selection, main.py selection helper, API parity (offscreen).

Two backends share one public API: ``GLViewport`` (``QOpenGLWidget``, default) and
``NativeViewport`` (native HWND, fallback). Under the offscreen Qt platform neither
creates the OCCT view (``is_ready`` is False) but selection / visibility / section
state is tracked in Python, and these tests run every semantic check on both classes.
"""

from __future__ import annotations

import inspect
import logging
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QWidget

import pdm_viewer.main as main_mod
from pdm_viewer.model import load_step
from pdm_viewer.viewer import STANDARD_VIEWS, SectionState, Viewport, get_backend, set_backend
from pdm_viewer.viewer.gl_viewport import GLViewport
from pdm_viewer.viewer.native_viewport import NativeViewport
from pdm_viewer.viewer.viewport import BACKEND_ENV_VAR, BACKENDS, DEFAULT_BACKEND, backend_class
from pdm_viewer.viewer.viewport_base import ViewportBase

CLASSES = {"gl": GLViewport, "native": NativeViewport}


@pytest.fixture(autouse=True)
def _clean_backend_selection(monkeypatch):
    """No env override, no explicit selection; restore whatever the process had afterwards."""
    monkeypatch.delenv(BACKEND_ENV_VAR, raising=False)
    previous = set_backend(None)
    yield
    set_backend(previous)


@pytest.fixture(params=BACKENDS)
def backend(request) -> str:
    return request.param


@pytest.fixture
def viewport(qtbot, backend):
    set_backend(backend)
    vp = Viewport()
    assert vp.backend == backend
    qtbot.addWidget(vp)
    vp.show()
    return vp


@pytest.fixture
def asm_viewport(viewport, fixtures_dir):
    viewport.display_model(load_step(fixtures_dir / "asm_demo.step"))
    return viewport


# --------------------------------------------------------------------- facade
def test_backend_tables():
    assert BACKENDS == ("gl", "native")
    assert DEFAULT_BACKEND == "gl"
    assert BACKEND_ENV_VAR == "PDM_VIEWER_VIEWPORT"
    assert GLViewport.backend == "gl"
    assert NativeViewport.backend == "native"


def test_default_is_gl(qtbot):
    assert get_backend() == "gl"
    vp = Viewport()
    qtbot.addWidget(vp)
    assert type(vp) is GLViewport
    assert vp.backend == "gl"


@pytest.mark.parametrize("name", BACKENDS)
def test_set_backend_selects_class(qtbot, name):
    set_backend(name)
    assert get_backend() == name
    vp = Viewport()
    qtbot.addWidget(vp)
    assert type(vp) is CLASSES[name]


def test_set_backend_is_case_insensitive_and_strips(qtbot):
    set_backend(" NATIVE ")
    assert get_backend() == "native"
    set_backend("Gl")
    assert get_backend() == "gl"


def test_set_backend_unknown_raises_and_keeps_selection():
    set_backend("native")
    with pytest.raises(ValueError):
        set_backend("opengl")
    with pytest.raises(ValueError):
        set_backend("")
    assert get_backend() == "native"


def test_set_backend_returns_previous_and_none_forgets():
    assert set_backend("native") is None
    assert set_backend("gl") == "native"
    assert set_backend(None) == "gl"
    assert get_backend() == "gl"  # default again
    assert set_backend(None) is None


def test_env_selects_backend(qtbot, monkeypatch):
    monkeypatch.setenv(BACKEND_ENV_VAR, "native")
    assert get_backend() == "native"
    vp = Viewport()
    qtbot.addWidget(vp)
    assert type(vp) is NativeViewport
    monkeypatch.setenv(BACKEND_ENV_VAR, "GL")
    assert get_backend() == "gl"


def test_env_invalid_falls_back_to_gl_with_warning(qtbot, monkeypatch, caplog):
    monkeypatch.setenv(BACKEND_ENV_VAR, "vulkan")
    with caplog.at_level(logging.WARNING):
        assert get_backend() == "gl"
    assert any("vulkan" in rec.getMessage() for rec in caplog.records)
    vp = Viewport()
    qtbot.addWidget(vp)
    assert type(vp) is GLViewport


def test_env_empty_is_ignored(monkeypatch):
    monkeypatch.setenv(BACKEND_ENV_VAR, "")
    assert get_backend() == "gl"


def test_set_backend_beats_env(monkeypatch):
    monkeypatch.setenv(BACKEND_ENV_VAR, "native")
    set_backend("gl")
    assert get_backend() == "gl"
    set_backend("native")
    monkeypatch.setenv(BACKEND_ENV_VAR, "gl")
    assert get_backend() == "native"
    set_backend(None)  # forgetting the choice lets the env apply again
    assert get_backend() == "gl"
    monkeypatch.setenv(BACKEND_ENV_VAR, "native")
    assert get_backend() == "native"


def test_precedence_chain(monkeypatch):
    assert get_backend() == "gl"  # default
    monkeypatch.setenv(BACKEND_ENV_VAR, "native")
    assert get_backend() == "native"  # env > default
    set_backend("gl")
    assert get_backend() == "gl"  # set_backend > env


def test_backend_class_helper():
    assert backend_class("gl") is GLViewport
    assert backend_class("NATIVE") is NativeViewport
    assert backend_class() is GLViewport
    set_backend("native")
    assert backend_class() is NativeViewport
    with pytest.raises(ValueError):
        backend_class("nope")


def test_isinstance_and_issubclass(qtbot, backend):
    set_backend(backend)
    vp = Viewport()
    qtbot.addWidget(vp)
    assert isinstance(vp, Viewport)
    assert isinstance(vp, ViewportBase)
    assert isinstance(vp, QWidget)
    assert issubclass(GLViewport, Viewport)
    assert issubclass(NativeViewport, Viewport)
    assert not isinstance(QWidget(), Viewport)
    assert not isinstance(object(), Viewport)
    assert not issubclass(QWidget, Viewport)
    assert not issubclass(int, Viewport)


def test_viewport_accepts_parent_positional_and_keyword(qtbot, backend):
    set_backend(backend)
    host = QWidget()
    qtbot.addWidget(host)
    a = Viewport(host)
    b = Viewport(parent=host)
    assert a.parent() is host and b.parent() is host
    assert type(a) is type(b) is CLASSES[backend]


def test_selection_is_read_at_construction_time(qtbot):
    """Changing the selection later does not alter a viewport that already exists."""
    set_backend("gl")
    first = Viewport()
    qtbot.addWidget(first)
    set_backend("native")
    second = Viewport()
    qtbot.addWidget(second)
    assert first.backend == "gl" and second.backend == "native"


def test_viewport_signals_on_facade_class():
    for name in ("view_changed", "part_clicked", "part_hovered", "selection_changed", "visibility_changed", "section_changed"):
        assert hasattr(Viewport, name)


# ------------------------------------------------------- main.select_viewport_backend
@pytest.mark.parametrize("cli", BACKENDS)
@pytest.mark.parametrize("env", [None, "gl", "native"])
@pytest.mark.parametrize("setting", BACKENDS)
def test_select_cli_flag_wins(monkeypatch, cli, env, setting):
    if env:
        monkeypatch.setenv(BACKEND_ENV_VAR, env)
    chosen = main_mod.select_viewport_backend(cli, SimpleNamespace(viewport_backend=setting))
    assert chosen == cli
    assert get_backend() == cli


@pytest.mark.parametrize("env", BACKENDS)
@pytest.mark.parametrize("setting", BACKENDS)
def test_select_env_beats_setting(monkeypatch, env, setting):
    monkeypatch.setenv(BACKEND_ENV_VAR, env)
    assert main_mod.select_viewport_backend(None, SimpleNamespace(viewport_backend=setting)) == env


@pytest.mark.parametrize("setting", BACKENDS)
def test_select_setting_used_without_flag_or_env(setting):
    assert main_mod.select_viewport_backend(None, SimpleNamespace(viewport_backend=setting)) == setting
    assert get_backend() == setting


def test_select_setting_with_real_settings_object():
    from pdm_viewer.config import Settings

    assert main_mod.select_viewport_backend(None, Settings(viewport_backend="native")) == "native"
    assert main_mod.select_viewport_backend(None, Settings()) == "gl"


@pytest.mark.parametrize("bad", ["vulkan", "  ", 3, ["gl"]])
def test_select_invalid_setting_falls_back_to_gl_with_note(capsys, bad):
    set_backend("native")  # an earlier selection must not survive an invalid setting
    chosen = main_mod.select_viewport_backend(None, SimpleNamespace(viewport_backend=bad))
    assert chosen == "gl"
    assert get_backend() == "gl"


def test_select_invalid_setting_prints_note_to_stderr(capsys):
    main_mod.select_viewport_backend(None, SimpleNamespace(viewport_backend="vulkan"))
    err = capsys.readouterr().err
    assert "vulkan" in err and "gl" in err


def test_select_missing_or_empty_setting_is_gl():
    assert main_mod.select_viewport_backend(None, SimpleNamespace()) == "gl"
    assert main_mod.select_viewport_backend(None, SimpleNamespace(viewport_backend=None)) == "gl"
    assert main_mod.select_viewport_backend(None, SimpleNamespace(viewport_backend="")) == "gl"


def test_select_setting_is_case_insensitive():
    assert main_mod.select_viewport_backend(None, SimpleNamespace(viewport_backend="NATIVE")) == "native"


def test_parse_args_viewport_flag():
    assert main_mod._parse_args(["--viewport", "native"]).viewport == "native"
    assert main_mod._parse_args(["--viewport", "GL"]).viewport == "gl"
    assert main_mod._parse_args([]).viewport is None
    with pytest.raises(SystemExit):
        main_mod._parse_args(["--viewport", "vulkan"])


# --------------------------------------------------------------- main() restores
def _record_backend(monkeypatch, seen: list[str], *, call_original: bool):
    original = main_mod._run

    def fake_run(app, args, context):
        seen.append(get_backend())
        return original(app, args, context) if call_original else 0

    monkeypatch.setattr(main_mod, "_run", fake_run)


@pytest.mark.parametrize("flag", BACKENDS)
def test_main_uses_flag_and_restores_selection(qapp, monkeypatch, flag):
    seen: list[str] = []
    _record_backend(monkeypatch, seen, call_original=False)
    other = "native" if flag == "gl" else "gl"
    set_backend(other)  # whatever was selected before main() ...
    assert main_mod.main(["--viewport", flag]) == 0
    assert seen == [flag]
    assert get_backend() == other  # ... is selected again afterwards
    set_backend(None)
    assert get_backend() == "gl"  # and "no explicit selection" is restored too


def test_main_restores_to_no_selection(qapp, monkeypatch):
    seen: list[str] = []
    _record_backend(monkeypatch, seen, call_original=False)
    main_mod.main(["--viewport", "native"])
    assert seen == ["native"]
    assert get_backend() == "gl"  # unselected -> default, not stuck on native
    monkeypatch.setenv(BACKEND_ENV_VAR, "native")
    assert get_backend() == "native"  # env applies again, so no explicit selection leaked


def test_main_restores_selection_when_run_raises(qapp, monkeypatch):
    def boom(app, args, context):
        raise RuntimeError("boom")

    monkeypatch.setattr(main_mod, "_run", boom)
    with pytest.raises(RuntimeError):
        main_mod.main(["--viewport", "native"])
    assert get_backend() == "gl"


def test_main_flag_beats_env_and_env_beats_setting(qapp, monkeypatch):
    seen: list[str] = []
    _record_backend(monkeypatch, seen, call_original=False)
    monkeypatch.setenv(BACKEND_ENV_VAR, "native")
    main_mod.main([])
    main_mod.main(["--viewport", "gl"])
    assert seen == ["native", "gl"]


def test_main_reads_setting(qapp, monkeypatch):
    from pdm_viewer.config import Settings, save_settings

    save_settings(Settings(viewport_backend="native"))
    seen: list[str] = []
    _record_backend(monkeypatch, seen, call_original=False)
    main_mod.main([])
    assert seen == ["native"]
    assert get_backend() == "gl"


@pytest.mark.parametrize("flag", BACKENDS)
def test_main_smoke_builds_window_with_selected_backend(qapp, monkeypatch, flag):
    """``main(["--smoke"])`` without a file runs a real MainWindow on each backend and restores."""
    monkeypatch.setattr(main_mod, "SMOKE_QUIT_MS", 50)
    created: list[str] = []
    from pdm_viewer.ui import main_window as mw

    original_init = mw.MainWindow.__init__

    def spy(self, *a, **k):
        original_init(self, *a, **k)
        created.append(self.viewport.backend)

    monkeypatch.setattr(mw.MainWindow, "__init__", spy)
    assert main_mod.main(["--smoke", "--viewport", flag]) == 0
    assert created == [flag]
    assert get_backend() == "gl"  # no selection leaked


# ---------------------------------------------------------------- API parity
# Public surface listed in HANDOFF section 6 (plus the properties tests rely on).
PUBLIC_METHODS = (
    "display_model", "clear", "fit_all", "set_standard_view", "set_projection", "rotate_by", "pan_by",
    "zoom_to", "select_at", "pick", "screenshot", "select", "clear_selection", "toggle_selected", "selected",
    "set_visible", "hide", "show", "isolate", "show_all", "hidden", "set_section", "section", "node_id_for",
)
PUBLIC_PROPERTIES = ("is_ready", "drag_mode", "perspective")
PUBLIC_SIGNALS = {
    "view_changed": (),
    "part_clicked": (str,),
    "part_hovered": (str,),
    "selection_changed": (list,),
    "visibility_changed": (set,),
    "section_changed": (object,),
}
# name -> expected parameter names after self (and keyword-only marker positions).
EXPECTED_PARAMS = {
    "display_model": ["model"],
    "clear": [],
    "fit_all": [],
    "set_standard_view": ["name"],
    "set_projection": ["perspective"],
    "rotate_by": ["ax_deg", "ay_deg"],
    "pan_by": ["dx_px", "dy_px"],
    "zoom_to": ["node_ids"],
    "select_at": ["pos", "toggle"],
    "pick": ["pos"],
    "screenshot": ["path"],
    "select": ["node_ids", "exclusive"],
    "clear_selection": [],
    "toggle_selected": ["node_id"],
    "selected": [],
    "set_visible": ["node_ids", "visible"],
    "hide": ["node_ids"],
    "show": ["node_ids"],
    "isolate": ["node_ids"],
    "show_all": [],
    "hidden": [],
    "set_section": ["state"],
    "section": [],
}


@pytest.mark.parametrize("name", PUBLIC_METHODS)
def test_both_backends_expose_method_with_same_signature(name):
    gl = getattr(GLViewport, name)
    native = getattr(NativeViewport, name)
    assert callable(gl) and callable(native)
    assert inspect.signature(gl) == inspect.signature(native), name
    if name in EXPECTED_PARAMS:
        params = [p for p in inspect.signature(gl).parameters if p != "self"]
        assert params == EXPECTED_PARAMS[name], name


def test_select_exclusive_is_keyword_only():
    for cls in (GLViewport, NativeViewport):
        param = inspect.signature(cls.select).parameters["exclusive"]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY and param.default is True


@pytest.mark.parametrize("name", PUBLIC_PROPERTIES)
def test_both_backends_expose_property(name):
    assert isinstance(getattr(GLViewport, name), property)
    assert isinstance(getattr(NativeViewport, name), property)


@pytest.mark.parametrize("name", sorted(PUBLIC_SIGNALS))
def test_both_backends_expose_signal(qtbot, name, backend):
    set_backend(backend)
    vp = Viewport()
    qtbot.addWidget(vp)
    sig = getattr(vp, name)
    received: list[tuple] = []
    sig.connect(lambda *args: received.append(args))
    assert hasattr(type(vp), name)
    # Emit with a payload of the declared type: it must round-trip through connect().
    payload = {"view_changed": (), "part_clicked": ("0/1",), "part_hovered": ("",), "selection_changed": (["a"],),
               "visibility_changed": ({"a"},), "section_changed": (None,)}[name]
    sig.emit(*payload)
    assert received == [payload]


def test_signal_signatures_match_between_backends():
    for name in PUBLIC_SIGNALS:
        assert getattr(GLViewport, name).__class__ is getattr(NativeViewport, name).__class__


def test_instance_attributes_exist_on_both(viewport):
    assert viewport.model is None
    assert viewport.is_ready is False  # offscreen: no OCCT view
    assert viewport.drag_mode == ""
    assert viewport.perspective is False
    assert viewport.view is None and viewport.context is None
    assert viewport.backend in BACKENDS


def test_drag_mode_is_read_only(viewport):
    with pytest.raises(AttributeError):
        viewport.drag_mode = "pan"
    with pytest.raises(AttributeError):
        viewport.is_ready = True


def test_standard_views_constant():
    assert STANDARD_VIEWS == ("front", "back", "top", "bottom", "left", "right", "isometric")


# --------------------------------------- existing API semantics, on both backends
def test_offscreen_not_ready_and_noops(viewport, tmp_path):
    assert viewport.is_ready is False
    for name in STANDARD_VIEWS:
        viewport.set_standard_view(name)
        viewport.set_standard_view(name.upper())  # case-insensitive
    viewport.fit_all()
    viewport.rotate_by(15, 0)
    viewport.pan_by(10, 10)
    assert viewport.select_at(QPoint(10, 10)) == ""
    assert viewport.pick(QPoint(10, 10)) == ""
    assert viewport.screenshot(tmp_path / "x.png") is False
    assert not (tmp_path / "x.png").exists()


def test_projection_flag_tracked(viewport):
    assert viewport.perspective is False
    viewport.set_projection(True)
    assert viewport.perspective is True
    viewport.set_projection(False)
    assert viewport.perspective is False


def test_unknown_view_rejected(viewport):
    with pytest.raises(ValueError):
        viewport.set_standard_view("diagonal")


def test_display_model_stores_and_clear_forgets(viewport, fixtures_dir):
    model = load_step(fixtures_dir / "box.step")
    viewport.display_model(model)
    assert viewport.model is model
    viewport.clear()
    assert viewport.model is None


def test_display_model_resets_selection_and_hidden_keeps_section(qtbot, asm_viewport, fixtures_dir):
    vp = asm_viewport
    state = SectionState(axis="Z", position=10.0)
    vp.set_section(state)
    vp.select(["0/0"])
    vp.hide(["0/1"])
    vp.display_model(load_step(fixtures_dir / "box.step"))
    assert vp.selected() == []
    assert vp.hidden() == set()
    assert vp.section() == state


def test_selection_semantics(qtbot, asm_viewport):
    vp = asm_viewport
    with qtbot.waitSignal(vp.selection_changed) as blocker:
        vp.select(["0/2"])
    assert blocker.args == [["0/2"]]
    assert vp.selected() == ["0/2"]
    vp.select(["0/0", "unknown", "0/3"])  # unknown ids and assembly ids ignored
    assert vp.selected() == ["0/0"]
    vp.select(["0/1"], exclusive=False)
    assert vp.selected() == ["0/0", "0/1"]
    vp.select(["0/1", "0/2", "0/2"], exclusive=False)  # duplicates ignored, order kept
    assert vp.selected() == ["0/0", "0/1", "0/2"]
    vp.toggle_selected("0/0")
    assert vp.selected() == ["0/1", "0/2"]
    with qtbot.assertNotEmitted(vp.selection_changed):
        vp.select(["0/1", "0/2"])  # unchanged
    vp.clear_selection()
    assert vp.selected() == []


def test_select_empty_clears_and_unknown_is_noop(qtbot, asm_viewport):
    vp = asm_viewport
    vp.select(["0/0"])
    with qtbot.assertNotEmitted(vp.selection_changed):
        vp.select(["nope"])
        vp.select(["0/3"])  # assembly id
        vp.select(["nope"], exclusive=False)
        vp.select([], exclusive=False)
    assert vp.selected() == ["0/0"]
    with qtbot.waitSignal(vp.selection_changed) as blocker:
        vp.select([])  # exclusive + empty = clear
    assert blocker.args == [[]]
    assert vp.selected() == []
    with qtbot.assertNotEmitted(vp.selection_changed):
        vp.select([])  # already empty


def test_selected_returns_copy(asm_viewport):
    vp = asm_viewport
    vp.select(["0/0"])
    vp.selected().append("0/1")
    assert vp.selected() == ["0/0"]
    vp.hide(["0/2"])
    vp.hidden().add("0/1")
    assert vp.hidden() == {"0/2"}


def test_visibility_semantics(qtbot, asm_viewport):
    vp = asm_viewport
    with qtbot.waitSignal(vp.visibility_changed) as blocker:
        vp.hide(["0/0"])
    assert blocker.args == [{"0/0"}]
    assert vp.hidden() == {"0/0"}
    with qtbot.assertNotEmitted(vp.visibility_changed):
        vp.hide(["0/0"])  # already hidden
        vp.hide(["unknown"])
    vp.show(["0/0"])
    assert vp.hidden() == set()
    vp.isolate(["0/3/0"])
    assert vp.hidden() == {"0/0", "0/1", "0/2"}
    vp.select(["0/1"])  # a hidden part may be selected and stays hidden
    assert vp.hidden() == {"0/0", "0/1", "0/2"}
    assert vp.selected() == ["0/1"]
    vp.set_visible(["0/1"], True)
    assert vp.hidden() == {"0/0", "0/2"}
    vp.set_visible(["0/1"], False)
    assert vp.hidden() == {"0/0", "0/1", "0/2"}
    vp.show_all()
    assert vp.hidden() == set()
    vp.zoom_to(["0/1"])
    vp.zoom_to([])
    vp.fit_all()


def test_isolate_empty_or_unknown_is_noop(qtbot, asm_viewport):
    vp = asm_viewport
    vp.hide(["0/1"])
    with qtbot.assertNotEmitted(vp.visibility_changed):
        vp.isolate([])
        vp.isolate(["nope"])
        vp.isolate(["0/3"])  # assembly id is not a leaf
    assert vp.hidden() == {"0/1"}


def test_isolate_all_leaves_shows_everything(asm_viewport):
    vp = asm_viewport
    vp.hide(["0/1"])
    vp.isolate(["0/0", "0/1", "0/2", "0/3/0"])
    assert vp.hidden() == set()


def test_widget_show_hide_still_work(viewport):
    viewport.hide()
    assert not viewport.isVisible()
    viewport.show()
    assert viewport.isVisible()


def test_section_semantics(qtbot, asm_viewport):
    vp = asm_viewport
    assert vp.section() is None
    state = SectionState(axis="Z", position=10.0)
    with qtbot.waitSignal(vp.section_changed) as blocker:
        vp.set_section(state)
    assert blocker.args == [state]
    assert vp.section() == state
    with qtbot.assertNotEmitted(vp.section_changed):
        vp.set_section(state)  # unchanged
    flipped = SectionState(axis="Z", position=10.0, flipped=True)
    vp.set_section(flipped)
    assert vp.section() == flipped
    off = SectionState(axis="Z", position=10.0, enabled=False)
    vp.set_section(off)
    assert vp.section() == off
    vp.set_section(None)
    assert vp.section() is None


def test_section_survives_clear(asm_viewport):
    vp = asm_viewport
    state = SectionState(axis="X", position=1.0)
    vp.set_section(state)
    vp.clear()
    assert vp.section() == state


def test_clear_resets_and_emits(qtbot, asm_viewport):
    vp = asm_viewport
    vp.select(["0/0"])
    vp.hide(["0/1"])
    with qtbot.waitSignals([vp.selection_changed, vp.visibility_changed]):
        vp.clear()
    assert vp.selected() == [] and vp.hidden() == set()
    with qtbot.assertNotEmitted(vp.selection_changed):
        vp.clear()  # already empty


def test_state_without_a_model_accepts_any_id(qtbot, viewport):
    """No model shown: ids cannot be validated, so they are stored as given."""
    viewport.select(["a", "b"])
    assert viewport.selected() == ["a", "b"]
    viewport.hide(["a"])
    assert viewport.hidden() == {"a"}
    viewport.isolate(["b"])  # no leaves known -> nothing to hide; isolate replaces the hidden set
    assert viewport.hidden() == set()


# -------------------------------------------------- lifecycle (try to break it)
def test_reparent_and_destroy_offscreen(qtbot, backend, fixtures_dir):
    set_backend(backend)
    host1, host2 = QWidget(), QWidget()
    qtbot.addWidget(host1)
    qtbot.addWidget(host2)
    vp = Viewport(host1)
    vp.display_model(load_step(fixtures_dir / "asm_demo.step"))
    vp.select(["0/0"])
    vp.hide(["0/2"])
    host1.show()
    vp.setParent(host2)
    host2.show()
    qtbot.wait(20)
    assert vp.selected() == ["0/0"] and vp.hidden() == {"0/2"}
    assert vp.model is not None
    vp.setParent(None)
    vp.deleteLater()
    qtbot.wait(20)


def test_many_construct_destroy_cycles(qtbot, backend):
    set_backend(backend)
    for _ in range(10):
        host = QWidget()
        vp = Viewport(host)
        host.show()
        qtbot.wait(5)
        host.close()
        host.deleteLater()
        del vp
    qtbot.wait(20)


def test_settings_roundtrip_of_backend_name():
    """The setting survives save/load and is what main.select_viewport_backend consumes."""
    from pdm_viewer.config import Settings, load_settings, save_settings

    save_settings(Settings(viewport_backend="native"))
    assert load_settings().viewport_backend == "native"
    assert main_mod.select_viewport_backend(None, load_settings()) == "native"
