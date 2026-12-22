"""Phase 10: the viewer's link to the session agent (``GoosePdm.Agent.<USERNAME>``).

Offscreen. The agent is a fake pipe server (``tests.fake_addin.FakeAddin`` with agent replies) on a
random name: the real ``GoosePdm.Agent.*`` pipe of a running agent is never used, and heartbeats
are off in every window unless a test injects a fake link and turns them on.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QLabel, QMessageBox

from pdm_viewer.config import Settings
from pdm_viewer.link import protocol
from pdm_viewer.link.agent import (
    AGENT_NOT_RUNNING,
    CONNECT_TIMEOUT_TEXT,
    AgentError,
    AgentLink,
    AgentState,
)
from pdm_viewer.link.client import pipe_exists
from pdm_viewer.ui.app_context import AppContext, ConnectionState
from pdm_viewer.ui.main_window import MainWindow
from tests.fake_addin import FakeAddin, random_pipe_name
from tests.server_support import closed_port_url

IDLE = {"connected": True, "seconds_left": 420, "backend": "Running", "timer": "idle", "last_error": None}


@pytest.fixture(autouse=True)
def _no_boxes(qapp, monkeypatch):
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: 0)
    monkeypatch.setattr(QMessageBox, "exec", lambda self, *a, **k: 0)


@pytest.fixture
def agent():
    fake = FakeAddin(random_pipe_name("Agent"))
    fake.replies = {"heartbeat": dict(IDLE), "goodbye": {}, "connect": {}, "status": dict(IDLE)}
    fake.start_listening()
    yield fake
    fake.stop()


def link_to(fake: FakeAddin, **kwargs) -> AgentLink:
    return AgentLink(fake.name, pid=4242, sleep=lambda s: None, **kwargs)


# ------------------------------------------------------------------ protocol and state
def test_agent_pipe_name_uses_the_user_name_as_is(monkeypatch):
    assert protocol.agent_pipe_name("Ann Lee") == "GoosePdm.Agent.Ann Lee"
    monkeypatch.setenv(protocol.USER_ENV_VAR, "RandomUser")
    assert protocol.agent_pipe_name() == "GoosePdm.Agent.RandomUser"


def test_state_from_reply_and_status_text():
    state = AgentState.from_reply(dict(IDLE))
    assert state == AgentState(True, 420, "Running", "idle", None)
    assert state.text == "Tailscale: connected · auto-disconnect in about 7 min"
    assert AgentState.from_reply({"connected": True, "seconds_left": 30}).text.endswith("about 1 min")
    assert AgentState.from_reply({"connected": True, "seconds_left": None}).text == "Tailscale: connected"
    down = AgentState.from_reply({"connected": False, "seconds_left": None, "backend": "Stopped", "last_error": "x"})
    assert down.text == "Tailscale: disconnected" and down.last_error == "x" and down.seconds_left is None
    junk = AgentState.from_reply({"connected": 1, "seconds_left": "5", "timer": 3})
    assert junk.seconds_left is None and junk.timer is None and junk.backend == "Unknown"


# ------------------------------------------------------------------ the link against a fake agent
def test_heartbeat_line_has_type_app_pid_v_and_id(agent):
    state = link_to(agent).heartbeat()
    assert state == AgentState(True, 420, "Running", "idle", None)
    (request,) = agent.requests
    assert request["type"] == "heartbeat" and request["app"] == "viewer" and request["pid"] == 4242
    assert request["v"] == 1 and isinstance(request["id"], str) and request["id"]


def test_default_pid_is_this_process(agent):
    import os

    AgentLink(agent.name).heartbeat()
    assert agent.requests[0]["pid"] == os.getpid()


def test_absent_pipe_is_silent():
    link = AgentLink(random_pipe_name("Agent"))
    assert not link.present()
    assert link.heartbeat() is None  # no exception, nothing to show
    link.goodbye()  # also silent


def test_real_pipe_probe_sees_the_fake_agent(agent):
    assert pipe_exists(agent.name)
    assert AgentLink(agent.name).present()


def test_heartbeat_refused_by_the_agent_is_none(agent):
    agent.replies["heartbeat"] = {"ok": False, "error": "Not a pid: x"}
    assert link_to(agent).heartbeat() is None


def test_goodbye_sends_app_and_pid(agent):
    link_to(agent).goodbye()
    (request,) = agent.requests
    assert request["type"] == "goodbye" and request["app"] == "viewer" and request["pid"] == 4242


def test_status_does_not_send_app(agent):
    assert link_to(agent).status().connected
    assert agent.types() == ["status"]


def test_connect_sends_connect_then_polls_status_until_connected(agent):
    answers = [{"connected": False, "backend": "Stopped"}] * 3 + [dict(IDLE)]
    agent.replies["status"] = lambda request: answers.pop(0) if len(answers) > 1 else answers[0]
    state = link_to(agent).connect(wait_seconds=20)
    assert state.connected and state.seconds_left == 420
    types = agent.types()
    assert types == ["connect", "status", "status", "status", "status"]


def test_connect_error_from_the_reply_is_raised_as_is(agent):
    agent.replies["connect"] = {"ok": False, "error": "Tailscale is busy. Try again in a moment."}
    with pytest.raises(AgentError, match=r"^Tailscale is busy\. Try again in a moment\.$"):
        link_to(agent).connect()
    assert agent.types() == ["connect"]  # no polling after a refusal


def test_connect_surfaces_a_new_last_error_from_status(agent):
    agent.replies["status"] = lambda request: (
        {"connected": False, "last_error": "tailscale up failed: not logged in"}
        if agent.types().count("connect") else {"connected": False, "last_error": None}
    )
    with pytest.raises(AgentError, match="not logged in"):
        link_to(agent).connect()


def test_connect_reports_a_repeated_error_at_once(agent):
    agent.replies["status"] = {"connected": False, "last_error": "login required"}
    link = link_to(agent)
    for _ in range(2):  # the same text as the earlier attempt is still this attempt's reason
        agent.requests.clear()
        with pytest.raises(AgentError, match="^login required$"):
            link.connect(wait_seconds=20)
        assert agent.types() == ["connect", "status"]


def test_connect_timeout_text_without_any_error(agent):
    agent.replies["status"] = {"connected": False}
    with pytest.raises(AgentError) as info:
        link_to(agent).connect(wait_seconds=0.05, poll_interval=0.01)
    assert str(info.value) == CONNECT_TIMEOUT_TEXT.format(seconds="0.05")


def test_connect_without_an_agent_says_it_is_not_running():
    with pytest.raises(AgentError) as info:
        AgentLink(random_pipe_name("Agent"), sleep=lambda s: None).connect()
    assert str(info.value) == AGENT_NOT_RUNNING


# ------------------------------------------------------------------ context and window
def server_window(qtbot, tmp_path, link: AgentLink | None, *, source="server", enable=True):
    settings = Settings(
        repository_source=source, server_url=closed_port_url(), repository_root=str(Path(__file__).parent / "fixtures"),
        cache_dir=str(tmp_path / "cache"), bambu_studio_exe="", solidworks_exe="",
    )
    context = AppContext(settings, persist=False, process_probe=lambda n: [], agent_link=link)
    win = MainWindow(settings=QSettings(str(tmp_path / "qt.ini"), QSettings.Format.IniFormat), context=context)
    win.show_error_dialogs = False
    qtbot.addWidget(win)
    win.show()
    if enable:
        context.start_agent_heartbeats()
    return win, context


def test_heartbeats_are_off_until_asked(qtbot, tmp_path, agent):
    win, context = server_window(qtbot, tmp_path, link_to(agent), enable=False)
    qtbot.wait(300)
    assert agent.requests == [] and not win.reconnect_button.isVisible() and not context.agent_present
    win.close()


def test_reconnect_is_hidden_without_the_agent_pipe(qtbot, tmp_path):
    link = AgentLink(random_pipe_name("Agent"))
    win, context = server_window(qtbot, tmp_path, link)
    qtbot.waitUntil(lambda: not context._agent_beating, timeout=5000)
    qtbot.wait(100)
    assert not context.agent_present and not win.reconnect_button.isVisible()
    win.close()


def test_reconnect_shows_with_the_agent_pipe_while_the_vault_is_disconnected(qtbot, tmp_path, agent):
    win, context = server_window(qtbot, tmp_path, link_to(agent))
    qtbot.waitUntil(win.reconnect_button.isVisible, timeout=10000)
    assert win.reconnect_button.text() == "Reconnect"
    assert agent.types()[0] == "heartbeat"
    win.close()


def test_status_bar_shows_no_tailscale_server_or_reconnect_while_connected(qtbot, tmp_path, agent):
    win, context = server_window(qtbot, tmp_path, link_to(agent))
    qtbot.waitUntil(lambda: context.agent_state is not None and context.connection is not None, timeout=15000)
    context.connection = ConnectionState(True, name="Dev User", role="engineer")
    context.connection_changed.emit(context.connection)
    assert context.agent_present and context.agent_state.connected
    assert win.connection_label.text() == "Vault: Dev User · engineer"
    assert not win.reconnect_button.isVisible() and not win.repo_label.isVisible()
    shown = [w.text() for w in win.statusBar().findChildren(QLabel) if w.isVisible()]
    assert not any("Tailscale" in text or context.server_url in text for text in shown), shown
    win.close()


def test_folder_mode_sends_no_heartbeat_and_hides_the_widgets(qtbot, tmp_path, agent):
    win, context = server_window(qtbot, tmp_path, link_to(agent), source="folder")
    qtbot.wait(300)
    assert agent.requests == []
    assert not win.reconnect_button.isVisible()
    win.close()


def test_reconnect_hides_when_the_agent_goes_away(qtbot, tmp_path, agent):
    present = [True]
    agent.replies["heartbeat"] = {"connected": False, "seconds_left": None, "backend": "Stopped", "timer": None}
    win, context = server_window(qtbot, tmp_path, link_to(agent, pipe_probe=lambda n: present[0]))
    qtbot.waitUntil(win.reconnect_button.isVisible, timeout=10000)
    present[0] = False
    context.agent_heartbeat_now()  # the 60 s timer's job
    qtbot.waitUntil(lambda: not win.reconnect_button.isVisible(), timeout=10000)
    win.close()


def test_reconnect_click_connects_polls_then_rechecks_the_vault(qtbot, tmp_path, agent):
    agent.replies["heartbeat"] = lambda request: (
        dict(IDLE) if agent.types().count("connect") else {"connected": False, "seconds_left": None, "backend": "Stopped"}
    )
    answers = [{"connected": False}, {"connected": False}, dict(IDLE)]
    agent.replies["status"] = lambda request: answers.pop(0) if len(answers) > 1 else answers[0]
    win, context = server_window(qtbot, tmp_path, link_to(agent))
    qtbot.waitUntil(win.reconnect_button.isVisible, timeout=10000)
    checks: list[object] = []
    context.connection_changed.connect(checks.append)
    win.reconnect_button.click()
    assert not win.reconnect_button.isEnabled() and "Reconnecting" in win.status_label.text()
    qtbot.waitUntil(lambda: "connect" in agent.types() and not context.agent_busy, timeout=15000)
    qtbot.waitUntil(lambda: len(checks) >= 1, timeout=15000)  # /health + /me re-run (unreachable here)
    assert context.agent_state is not None and context.agent_state.connected
    qtbot.waitUntil(win.reconnect_button.isEnabled, timeout=10000)
    win.close()


def test_reconnect_error_is_shown_readably(qtbot, tmp_path, agent):
    agent.replies["connect"] = {"ok": False, "error": "Tailscale is not installed (tailscale.exe not found)."}
    win, context = server_window(qtbot, tmp_path, link_to(agent))
    qtbot.waitUntil(win.reconnect_button.isVisible, timeout=10000)
    win.reconnect_button.click()
    qtbot.waitUntil(lambda: not context.agent_busy and agent.types().count("connect") == 1, timeout=15000)
    qtbot.waitUntil(lambda: "not installed" in win.status_label.text(), timeout=15000)
    qtbot.waitUntil(win.reconnect_button.isEnabled, timeout=5000)
    # The connection re-check (server unreachable here) must not wipe the agent's explanation.
    qtbot.waitUntil(lambda: win.connection_label.text() == "Server unreachable", timeout=15000)
    assert "not installed" in win.status_label.text()
    win.close()


def test_closing_sends_goodbye_and_never_blocks(qtbot, tmp_path, agent):
    win, context = server_window(qtbot, tmp_path, link_to(agent))
    qtbot.waitUntil(lambda: context._agent_sent, timeout=10000)
    started = time.monotonic()
    win.close()
    assert time.monotonic() - started < 5
    qtbot.waitUntil(lambda: "goodbye" in agent.types(), timeout=5000)
    goodbye = [r for r in agent.requests if r["type"] == "goodbye"][0]
    assert goodbye["app"] == "viewer" and goodbye["pid"] == 4242
    context.shutdown_agent()  # twice is harmless
    assert agent.types().count("goodbye") == 1


def test_closing_with_a_silent_agent_is_bounded(qtbot, tmp_path, agent):
    win, context = server_window(qtbot, tmp_path, link_to(agent))
    qtbot.waitUntil(lambda: context._agent_sent, timeout=10000)
    agent.silent = True
    started = time.monotonic()
    win.close()
    assert time.monotonic() - started < 6  # goodbye uses short timeouts and a bounded wait


def test_no_goodbye_when_no_heartbeat_was_ever_accepted(qtbot, tmp_path):
    agent = FakeAddin(random_pipe_name("Agent"))
    agent.replies = {"goodbye": {}}
    agent.start_listening()
    try:
        link = AgentLink(agent.name, pid=1, pipe_probe=lambda n: False)
        win, context = server_window(qtbot, tmp_path, link)
        qtbot.wait(300)
        win.close()
        qtbot.wait(200)
        assert agent.requests == []
    finally:
        agent.stop()
