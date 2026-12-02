"""Smoke tests for the tray app with a real Qt event loop, headless (skipped without PyQt6)."""

import os
from datetime import datetime, timedelta

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PyQt6.QtWidgets", exc_type=ImportError)

from signalbox import tray_app  # noqa: E402
from signalbox.helpers import format_timestamp  # noqa: E402
from signalbox.runtime import (  # noqa: E402
    load_tray_state,
    save_group_runtime_state,
    save_task_runtime_state,
    setting_with_tray_override,
)


def menu_texts(tray):
    return [action.text() for action in tray.menu.actions()]


def row(action):
    """(colour marker, rest of the label) of a menu row."""
    marker, _, rest = action.text().partition(" ")
    return marker, rest


def row_name(action):
    return row(action)[1].split("  ·  ")[0]


@pytest.fixture
def home(sb_home, monkeypatch):
    opened = []
    monkeypatch.setattr(tray_app, "_open", opened.append)
    sb_home.opened = opened
    sb_home.write_tasks([{"name": "ok", "command": "true"}, {"name": "bad", "command": "false"}])
    sb_home.write_groups([{"name": "every15", "tasks": ["ok"], "schedule": "*/15 * * * *"}])
    return sb_home


def test_shows_failures_overdue_groups_and_opens_logs(home):
    source = str(home.config_dir / "tasks" / "tasks.yaml")
    recent = format_timestamp(datetime.now() - timedelta(minutes=1))
    save_task_runtime_state("ok", source, recent, "success")
    save_task_runtime_state("bad", source, recent, "failed")
    old = format_timestamp(datetime.now() - timedelta(hours=3))
    save_group_runtime_state("every15", str(home.config_dir / "groups" / "groups.yaml"), old, "success", 1, 1, 1)
    log_dir = home.path / "logs" / "bad"
    log_dir.mkdir(parents=True)
    (log_dir / f"{recent}.log").write_text("Return code: 1\n")

    tray = tray_app.SignalboxTray()

    assert tray.status["colour"] == "red"
    assert "1 failed: bad" in tray.tray.toolTip() and "1 overdue: every15" in tray.tray.toolTip()
    texts = menu_texts(tray)
    assert texts[0] == "🔴 signalbox: 1 failed, 1 late"  # the summary has the icon's colour
    assert "🔴 bad  ·  failed 1 min ago" in texts  # under "Needs attention"
    group = next(a for a in tray.menu.actions() if a.menu() and row_name(a) == "every15")
    assert row(group)[0] == "🟡" and "overdue" in group.text()
    assert [row(a) for a in group.menu().actions()][0][0] == "🟢"
    assert [row_name(a) for a in group.menu().actions()] == ["ok"]  # its tasks, in a submenu
    others = next(a for a in tray.menu.actions() if a.text() == "Other tasks")
    assert [row_name(a) for a in others.menu().actions()] == ["bad"]
    bad = next(a for a in tray.menu.actions() if row_name(a) == "bad")
    bad.trigger()
    assert home.opened == []  # a status row does nothing when clicked
    next(a for a in tray.menu.actions() if a.text().strip() == "📄 Open bad log").trigger()
    assert home.opened == [str(log_dir / f"{recent}.log")]
    texts = menu_texts(tray)
    late = next(i for i, t in enumerate(texts) if t.startswith("🟡 every15  ·  overdue"))
    assert texts[late + 1].strip() == "▶ Run every15 now in a terminal…"  # the fix, right under the problem


def test_mark_seen_turns_failures_green_and_switch_mutes_both_notification_kinds(home):
    source = str(home.config_dir / "tasks" / "tasks.yaml")
    save_task_runtime_state("bad", source, format_timestamp(datetime.now() - timedelta(minutes=1)), "failed")
    tray = tray_app.SignalboxTray()
    assert tray.status["colour"] == "red"

    seen = next(a for a in tray.menu.actions() if a.text() == "Mark all as seen")
    assert seen.isEnabled()
    seen.trigger()
    assert tray.status["colour"] == "green"
    assert any(a.text() == "Mark all as unseen" for a in tray.menu.actions())  # the item now undoes it
    assert load_tray_state()["ignore_failures_before"] > 0

    next(a for a in tray.menu.actions() if a.text() == "Notifications").setChecked(False)
    assert setting_with_tray_override("alerts.notifications.enabled", True) is False
    assert setting_with_tray_override("group_notifications.enabled", True) is False


def test_unreadable_state_keeps_last_view(home, monkeypatch):
    tray = tray_app.SignalboxTray()
    before = tray.status

    def broken(**_kwargs):
        raise ValueError("half-written file")

    icons = []
    real_icon = tray_app.QIcon
    monkeypatch.setattr(tray_app, "QIcon", lambda path: icons.append(os.path.basename(path)) or real_icon(path))
    monkeypatch.setattr(tray_app, "read_status", broken)
    tray.refresh()

    assert tray.status is before
    assert "half-written file" in tray.tray.toolTip()
    assert icons == ["yellow.png"]  # never green while it cannot see the state


def test_no_rebuild_while_the_menu_is_open(home, monkeypatch):
    tray = tray_app.SignalboxTray()
    menu = tray.menu
    menu.aboutToShow.emit()  # what a Linux panel sends: the QMenu itself is never shown there
    tray.refresh()
    assert tray.menu is menu
    monkeypatch.setattr(tray_app.QTimer, "singleShot", lambda _ms, fn: fn())
    menu.aboutToHide.emit()
    assert tray.menu_opened_at is None and tray.menu is menu  # nothing changed: same menu, same item ids

    save_task_runtime_state(
        "bad", str(home.config_dir / "tasks" / "tasks.yaml"), format_timestamp(datetime.now()), "failed"
    )
    menu.aboutToShow.emit()
    menu.aboutToHide.emit()
    assert tray.menu is not menu  # rebuilt once it closed with something new to show


def test_opening_a_group_keeps_its_items_alive(home, monkeypatch):
    """quickshell's order when you step into a group: top menu opened, top menu closed, submenu opened."""
    monkeypatch.setattr(tray_app.QTimer, "singleShot", lambda _ms, fn: fn())
    tray = tray_app.SignalboxTray()
    menu = tray.menu
    group = next(a.menu() for a in menu.actions() if a.menu() and row_name(a) == "every15")

    menu.aboutToShow.emit()
    menu.aboutToHide.emit()
    group.aboutToShow.emit()
    save_task_runtime_state(  # something changes while the group is open
        "bad", str(home.config_dir / "tasks" / "tasks.yaml"), format_timestamp(datetime.now()), "failed"
    )
    tray.refresh()

    assert tray.menu is menu and "1 failed" in tray.tray.toolTip()  # the open group is not torn down

    monkeypatch.setattr(tray_app.time, "monotonic", lambda: tray.menu_opened_at + 30)
    tray.refresh()
    assert tray.menu is menu  # still open after 30 s of reading the group

    group.aboutToHide.emit()  # the menu closed from inside the group
    assert tray.menu is not menu  # rebuilt with the change


def test_a_panel_that_never_reports_the_close_does_not_freeze_the_tray(home, monkeypatch):
    tray = tray_app.SignalboxTray()
    menu = tray.menu
    menu.aboutToShow.emit()  # quickshell sends this, but never the close
    home.write_tasks([{"name": "bad", "command": "false"}])
    save_task_runtime_state(
        "bad", str(home.config_dir / "tasks" / "tasks.yaml"), format_timestamp(datetime.now()), "failed"
    )

    tray.refresh()
    assert tray.menu is menu and "1 failed" in tray.tray.toolTip()  # icon and tooltip still follow the state

    monkeypatch.setattr(tray_app.time, "monotonic", lambda: tray.menu_opened_at + tray_app.MENU_OPEN_LIMIT)
    tray.refresh()
    assert tray.menu is not menu  # the menu too, once the limit has passed


def test_text_poll_interval_falls_back_instead_of_crashing(home):
    home.write_settings({"tray": {"poll_interval": "30"}})
    tray = tray_app.SignalboxTray()
    assert tray.timer.interval() == 30_000


def test_notifies_once_when_a_group_becomes_overdue(home, monkeypatch):
    home.write_settings({"group_notifications": {"enabled": True}})
    sent = []
    monkeypatch.setattr(tray_app, "send_notification", lambda title, message: sent.append(message))
    old = format_timestamp(datetime.now() - timedelta(hours=3))
    save_group_runtime_state("every15", str(home.config_dir / "groups" / "groups.yaml"), old, "success", 1, 1, 1)

    tray = tray_app.SignalboxTray()
    tray.refresh()  # still overdue: no second notification

    assert sent == ["Did not run when due: every15"]


def test_group_shows_the_worst_colour_of_its_tasks(home):
    now = format_timestamp(datetime.now() - timedelta(minutes=1))
    save_group_runtime_state("every15", str(home.config_dir / "groups" / "groups.yaml"), now, "success", 1, 1, 1)
    save_task_runtime_state("ok", str(home.config_dir / "tasks" / "tasks.yaml"), now, "failed")  # a later run failed

    tray = tray_app.SignalboxTray()

    group = next(a for a in tray.menu.actions() if row_name(a) == "every15")
    assert row(group)[0] == tray_app.MARKERS["red"]


def test_mark_all_as_unseen_undoes_mark_all_as_seen(home):
    source = str(home.config_dir / "tasks" / "tasks.yaml")
    save_task_runtime_state("bad", source, format_timestamp(datetime.now() - timedelta(minutes=1)), "failed")
    tray = tray_app.SignalboxTray()

    next(a for a in tray.menu.actions() if a.text() == "Mark all as seen").trigger()
    assert tray.status["colour"] == "green"
    next(a for a in tray.menu.actions() if a.text() == "Mark all as unseen").trigger()
    assert tray.status["colour"] == "red"
    assert any(a.text() == "Mark all as seen" and a.isEnabled() for a in tray.menu.actions())


def test_a_waiting_root_group_opens_a_terminal_running_run_root(home, monkeypatch):
    home.write_tasks(
        [{"name": "ok", "command": "true", "root": True}, {"name": "ok2", "command": "true", "root": True}]
    )
    home.write_groups(
        [
            {"name": "every15", "tasks": ["ok"], "schedule": "*/15 * * * *"},
            {"name": "hourly", "tasks": ["ok2"], "schedule": "0 * * * *"},
        ]
    )
    home.write_settings({"group_notifications": {"enabled": True}})
    launched, notified = [], []
    monkeypatch.setattr(tray_app.subprocess, "Popen", lambda argv, **_: launched.append(argv))
    monkeypatch.setattr(tray_app, "terminal_command", lambda args: ["term"] + args)
    monkeypatch.setattr(tray_app, "send_notification", lambda title, message: notified.append(title))

    tray = tray_app.SignalboxTray()

    assert tray.status["colour"] == "yellow" and notified == ["signalbox: waiting for you"]
    waiting = next(a for a in tray.menu.actions() if row(a)[1].startswith("every15  ·  needs root"))
    assert row(waiting)[0] == "🟡"
    waiting.trigger()
    assert launched == []  # a status row does nothing when clicked
    run = next(a for a in tray.menu.actions() if a.text().strip() == "▶ Run every15 in a terminal (sudo)…")
    run.trigger()
    next(a for a in tray.menu.actions() if a.text().startswith("▶ Run all 2 waiting")).trigger()
    assert launched == [["term", "run-root", "every15"], ["term", "run-root"]]

    monkeypatch.setattr(tray_app, "terminal_command", lambda args: None)  # no terminal: copy the command
    run.trigger()
    assert tray_app.QApplication.clipboard().text() == "signalbox run-root every15"
