"""Signalbox tray icon: a status monitor.

The tray never runs tasks itself. cron/systemd run them and the CLI records each run in
runtime/; every tray.poll_interval seconds the tray reads that state again and
shows it (see tray_status.compute_status for what each colour means). For a group that
is overdue or waiting for root, the tray can open a terminal in which the user runs
`signalbox run-overdue` or `signalbox run-root` (and answers sudo there).
"""

import argparse
import os
import platform
import signal
import subprocess
import sys
import time
from pathlib import Path

try:
    from PyQt6.QtCore import QTimer
    from PyQt6.QtGui import QAction, QIcon
    from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon
except ImportError:
    sys.stderr.write(
        "Signalbox tray requires PyQt6, which is not installed.\n"
        "Install it with: pip install 'signalbox[tray]'  (or: pipx install 'signalbox[tray]')\n"
    )
    raise SystemExit(1)

from .config import find_config_home, get_config_value
from .helpers import get_resolved_log_dir
from .log_manager import get_latest_log
from .notifications import send_notification
from .runtime import load_tray_state, save_tray_state, set_tray_setting, setting_with_tray_override
from .tray_status import read_status, terminal_command
from .validator import _invalid_whole_number

ICON_DIR = Path(__file__).parent / "icons"
# The tray's Notifications switch mutes both kinds of desktop notification the CLI sends
NOTIFICATION_SETTINGS = ("alerts.notifications.enabled", "group_notifications.enabled")
# Each row starts with its status colour as text: some panels (quickshell) show every row
# icon as the same image. Grey is for "never run" and skipped on purpose.
MARKERS = {"green": "🟢", "yellow": "🟡", "red": "🔴", "grey": "⚪"}
STATUS_COLOURS = {
    "success": "green",
    "failed": "red",
    "partial": "red",
    "alert": "red",
    "overdue": "yellow",
    "waiting": "yellow",
}
# What a click on an overdue or waiting group runs in a terminal
CATCH_UP_COMMANDS = {"overdue": "run-overdue", "waiting": "run-root"}
# A backstop for panels that never report that the menu closed: after this many seconds, rebuild it anyway
MENU_OPEN_LIMIT = 120


def _label(colour, name, detail=""):
    """A menu row: its colour marker, name and detail."""
    return f"{MARKERS[colour]} {name}  ·  {detail}" if detail else f"{MARKERS[colour]} {name}"


def _shorten(text, limit=50):
    """One menu line: long alert messages are cut, so the menu does not get very wide."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _open(path):
    """Open a file or folder with the desktop's default application."""
    subprocess.Popen(["open" if platform.system() == "Darwin" else "xdg-open", path])


class SignalboxTray:
    """The tray icon and its menu, rebuilt from the runtime state on every poll."""

    def __init__(self, verbose=False):
        self.verbose = verbose
        self.app = QApplication.instance() or QApplication(sys.argv)
        self.app.setQuitOnLastWindowClosed(False)
        self.tray = QSystemTrayIcon(self.app)
        self.tray.setIcon(QIcon(str(ICON_DIR / "green.png")))
        self.menu = None
        self.menu_shows = None  # what the current menu was built from: rebuild only when it changes
        # Set from the menu's signals: on Linux the panel draws the menu, so QMenu.isVisible() stays False
        self.menu_opened_at = None
        self.status = None
        self.late_seen = set()

        self.timer = QTimer()
        self.timer.timeout.connect(self.refresh)
        poll_interval = get_config_value("tray.poll_interval", 30)
        if _invalid_whole_number(poll_interval, minimum=1):
            print(f"tray.poll_interval must be a whole number >= 1, got {poll_interval!r}; using 30", file=sys.stderr)
            poll_interval = 30
        self.timer.start(poll_interval * 1000)
        self.refresh()
        self.tray.show()

    def refresh(self):
        """Read the state once and update the icon, tooltip and menu."""
        try:
            self.status = read_status()
        except Exception as e:
            # e.g. a config file saved half-way: keep the menu, but never stay green while blind
            self.tray.setIcon(QIcon(str(ICON_DIR / "yellow.png")))
            self.tray.setToolTip(f"signalbox: cannot read the state: {e}")
            if self.verbose:
                print(f"[tray] refresh failed: {e}", file=sys.stderr)
            return
        self.tray.setIcon(QIcon(str(ICON_DIR / f"{self.status['colour']}.png")))
        self.tray.setToolTip(self.status["tooltip"])
        self._notify_new_late()
        if self.verbose:
            print(f"[tray] {self.status['colour']}: {self.status['tooltip']}")
        if self.menu_opened_at is not None and time.monotonic() - self.menu_opened_at < MENU_OPEN_LIMIT:
            return  # rebuilding would close the menu under the user; aboutToHide (or the limit) rebuilds it
        self.menu_opened_at = None
        # A rebuild gives every item a new id: a panel still showing the old menu (or a submenu
        # of it) would then show nothing and send clicks to ids that no longer exist
        shows = (self.status, bool(setting_with_tray_override(NOTIFICATION_SETTINGS[0], True)))
        if shows == self.menu_shows:
            return
        self.menu_shows = shows
        self.menu = self._build_menu(self.status)
        self.tray.setContextMenu(self.menu)

    def _notify_new_late(self):
        """Notify once when a group becomes overdue or waiting: a run that never started sends no other notification."""
        late = {
            (name, row_status) for _, name, _, row_status in self.status["groups"] if row_status in CATCH_UP_COMMANDS
        }
        new = late - self.late_seen
        self.late_seen = late  # a group that recovers and is late again notifies again
        if not new or not setting_with_tray_override("group_notifications.enabled", True):
            return
        overdue = sorted(name for name, row_status in new if row_status == "overdue")
        waiting = sorted(name for name, row_status in new if row_status == "waiting")
        if overdue:
            send_notification("signalbox: group overdue", f"Did not run when due: {', '.join(overdue)}")
        if waiting:
            send_notification(
                "signalbox: waiting for you",
                f"Needs root: {', '.join(waiting)}. Click it in the tray menu to run it in a terminal.",
            )

    def _build_menu(self, status):
        """Summary, then what needs attention, then each group with its tasks in a submenu, then actions.

        One rule, so a click never surprises: coloured rows only show status and do nothing
        when clicked; everything that does something says so (▶ runs in a terminal, 📄 opens a log).
        """
        menu = QMenu()
        attention = {name: colour for colour, name, _ in status["attention"]}
        task_names = {row[1] for row in status["tasks"] if row[3] != "never"}
        late_groups = {row[1]: row[3] for row in status["groups"] if row[3] in CATCH_UP_COMMANDS}

        def add_row(parent, colour, name, detail):
            """A status row: its colour, name and detail. Clicking it does nothing."""
            parent.addAction(QAction(_label(colour, name, detail), parent))

        def add_action(parent, text, handler):
            action = QAction(text, parent)
            action.triggered.connect(lambda _checked=False: handler())
            parent.addAction(action)

        def add_fix(name):
            """The action under an item that needs attention: run a late group, or open a task's log."""
            if late_groups.get(name) == "waiting":
                add_action(
                    menu, f"     ▶ Run {name} in a terminal (sudo)…", lambda: self._run_in_terminal(["run-root", name])
                )
            elif late_groups.get(name) == "overdue":
                add_action(
                    menu, f"     ▶ Run {name} now in a terminal…", lambda: self._run_in_terminal(["run-overdue", name])
                )
            elif name in task_names:
                add_action(menu, f"     📄 Open {name} log", lambda: self._open_latest_log(name))

        def add_task_row(parent, row):
            _, name, detail, row_status = row
            add_row(parent, attention.get(name) or STATUS_COLOURS.get(row_status, "grey"), name, detail)

        summary = QAction(_label(status["colour"], f"signalbox: {status['summary']}"), menu)
        summary.setEnabled(False)
        menu.addAction(summary)

        if status["attention"]:
            menu.addSection("Needs attention")
            for colour, name, reason in status["attention"]:
                add_row(menu, colour, name, _shorten(reason))
                add_fix(name)
            waiting = [name for name, row_status in late_groups.items() if row_status == "waiting"]
            if len(waiting) > 1:
                add_action(
                    menu,
                    f"▶ Run all {len(waiting)} waiting groups in a terminal (sudo)…",
                    lambda: self._run_in_terminal(["run-root"]),
                )

        if status["groups"]:
            menu.addSection("Groups")
            for row in status["groups"]:
                _, name, detail, row_status = row
                colour = attention.get(name) or STATUS_COLOURS.get(row_status, "grey")
                # a group shows the worst colour of its tasks too, so the problem is easy to find
                member_colours = {attention.get(task_row[1]) for task_row in status["group_tasks"].get(name, [])}
                colour = next((c for c in ("red", "yellow") if c in member_colours | {colour}), colour)
                submenu = menu.addMenu(_label(colour, name, detail))
                for task_row in status["group_tasks"].get(name, []):
                    add_task_row(submenu, task_row)
                if submenu.isEmpty():
                    submenu.addAction("No tasks").setEnabled(False)
            if status["other_tasks"]:
                others = menu.addMenu("Other tasks")
                for task_row in status["other_tasks"]:
                    add_task_row(others, task_row)
        else:
            menu.addSection("Tasks")
            for task_row in status["other_tasks"] or [("", "No tasks configured", "", "never")]:
                add_task_row(menu, task_row)

        menu.addSeparator()
        # One item: "seen" when there is something to hide, else "unseen" to undo the last "seen"
        if status["can_mark_seen"] or not status.get("can_mark_unseen"):
            seen = QAction("Mark all as seen", menu)
            seen.setEnabled(status["can_mark_seen"])
            seen.triggered.connect(self._mark_seen)
        else:
            seen = QAction("Mark all as unseen", menu)
            seen.triggered.connect(self._mark_unseen)
        menu.addAction(seen)
        notifications = QAction("Notifications", menu)
        notifications.setCheckable(True)
        notifications.setChecked(bool(setting_with_tray_override(NOTIFICATION_SETTINGS[0], True)))
        notifications.toggled.connect(self._set_notifications)
        menu.addAction(notifications)
        for label, handler in (
            ("Open logs folder", lambda: _open(get_resolved_log_dir())),
            ("Open config folder", lambda: _open(os.path.join(find_config_home(), "config"))),
            ("Quit", self.app.quit),
        ):
            action = QAction(label, menu)
            action.triggered.connect(handler)
            menu.addAction(action)

        # A panel reports each submenu it opens and closes too: stepping into a group is
        # "top menu closed, group opened", so the open state holds; closing from a group refreshes
        for shown in [menu] + [action.menu() for action in menu.actions() if action.menu()]:
            shown.aboutToShow.connect(lambda: setattr(self, "menu_opened_at", time.monotonic()))
            shown.aboutToHide.connect(self._menu_closed)
        return menu

    def _menu_closed(self):
        self.menu_opened_at = None
        QTimer.singleShot(100, self.refresh)

    def _run_in_terminal(self, args):
        """Open a terminal that runs `signalbox ARGS`; with no terminal found, copy the command instead."""
        argv = terminal_command(args)
        if argv:
            try:
                subprocess.Popen(argv, start_new_session=True)
                return
            except OSError as e:
                if self.verbose:
                    print(f"[tray] cannot open a terminal: {e}", file=sys.stderr)
        command = "signalbox " + " ".join(args)
        QApplication.clipboard().setText(command)
        send_notification("signalbox: no terminal found", f"Set tray.terminal in signalbox.yaml. Copied: {command}")

    def _open_latest_log(self, task_name):
        log_path, exists = get_latest_log(task_name)
        if exists:
            _open(log_path)

    def _set_notifications(self, enabled):
        for key in NOTIFICATION_SETTINGS:
            set_tray_setting(key, enabled)

    def _mark_seen(self):
        """Stop counting failures and alerts from runs before now (overdue groups still show)."""
        state = load_tray_state()
        state["seen_previous"] = state.get("ignore_failures_before", 0)  # so "Mark all as unseen" can undo it
        state["ignore_failures_before"] = int(time.time())
        save_tray_state(state)
        self.refresh()

    def _mark_unseen(self):
        """Undo the last "Mark all as seen": the failures and alerts it hid count again."""
        state = load_tray_state()
        state["ignore_failures_before"] = state.pop("seen_previous", 0)
        save_tray_state(state)
        self.refresh()

    def run(self):
        return self.app.exec()


def main():
    """Entry point for the signalbox-tray command."""
    parser = argparse.ArgumentParser(description="Signalbox tray icon: shows the status of tasks and groups")
    parser.add_argument("-v", "--verbose", action="store_true", help="Print each status update")
    args = parser.parse_args()

    if not get_config_value("tray.enabled", True):
        print("The tray is disabled (tray.enabled: false in signalbox.yaml)")
        sys.exit(0)
    # Qt's event loop never returns to Python's signal handler, so let Ctrl+C end the process directly
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    sys.exit(SignalboxTray(verbose=args.verbose).run())


if __name__ == "__main__":
    main()
