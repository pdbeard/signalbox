"""root: true tasks, run-root, and the tray's terminal command.

The root helper runs for real here, but without sudo (root_runner.SUDO is emptied),
so everything except the sudo prompt itself is exercised end to end.
"""

from datetime import datetime, timedelta

import pytest
import yaml
from click.testing import CliRunner

from signalbox import root_runner, tray_status
from signalbox.cli import cli
from signalbox.executor import prepare_run
from signalbox.helpers import format_timestamp
from signalbox.validator import prompting_sudo


@pytest.fixture
def run():
    runner = CliRunner()

    def invoke(*args, **kwargs):
        return runner.invoke(cli, list(args), catch_exceptions=False, **kwargs)

    return invoke


@pytest.fixture(autouse=True)
def fake_sudo(monkeypatch):
    """Run the helper as this user, with a terminal; stop it after each test."""
    monkeypatch.setattr(root_runner, "SUDO", [])
    monkeypatch.setattr(root_runner, "has_terminal", lambda: True)
    monkeypatch.setattr(root_runner, "_helper", None)
    monkeypatch.setattr(root_runner, "_refused", False)
    yield
    if root_runner._helper is not None:
        root_runner._stop(root_runner._helper)


def task(name, command="echo ok", **extra):
    return {"name": name, "description": f"{name} task", "command": command, **extra}


def root_home(sb_home, command="echo as-root", **extra):
    sb_home.write_tasks([task("check", command, root=True, **extra), task("plain")])
    sb_home.write_groups(
        [
            {"name": "rootg", "description": "d", "tasks": ["check"], "schedule": "*/15 * * * *"},
            {"name": "plaing", "description": "d", "tasks": ["plain"], "schedule": "*/15 * * * *"},
        ]
    )


def group_state(sb_home):
    path = next((sb_home.path / "runtime" / "groups").glob("runtime_*.yaml"))
    return yaml.safe_load(path.read_text())["groups"]


class TestRunRoot:
    def test_shows_the_commands_asks_then_runs_through_the_helper(self, sb_home, run):
        root_home(sb_home)

        result = run("run-root", input="y\n")

        assert result.exit_code == 0, result.output
        assert "These commands run as root:" in result.output and "echo as-root" in result.output
        assert "Running: rootg" in result.output and "plaing" not in result.output
        assert "as-root" in sb_home.logs("check")[-1].read_text()  # logs written by this (user) process
        assert group_state(sb_home)["rootg"]["last_status"] == "success"
        assert run("run-root").output.strip() == "No group is waiting for root."

    def test_the_list_shows_run_if_and_variable_names(self, sb_home, run):
        root_home(sb_home, run_if="test -e /", env={"LD_PRELOAD": "/x.so"})

        result = run("run-root", input="n\n")

        assert "run_if: test -e /" in result.output and "env: LD_PRELOAD" in result.output

    def test_saying_no_runs_nothing(self, sb_home, run):
        root_home(sb_home)

        result = run("run-root", input="n\n")

        assert "Nothing ran." in result.output and sb_home.logs("check") == []

    def test_timeout_and_failure_are_reported_like_any_task(self, sb_home, run):
        root_home(sb_home, command="echo started; sleep 5", timeout=1)

        result = run("run-root", "rootg", input="y\n")

        assert result.exit_code == 1 and "1 group(s) failed: rootg" in result.output
        assert "TIMED OUT after 1s" in sb_home.logs("check")[-1].read_text()

    def test_a_group_without_root_tasks_is_refused(self, sb_home, run):
        root_home(sb_home)
        assert run("run-root", "plaing").exit_code == 1

    def test_without_a_terminal_it_fails_at_once_and_never_starts_sudo(self, sb_home, run, monkeypatch):
        root_home(sb_home)
        monkeypatch.setattr(root_runner, "has_terminal", lambda: False)

        assert "needs a terminal" in run("run-root").output
        result = run("group", "run", "rootg")  # e.g. an old cron line
        assert result.exit_code == 0 and "Group rootg not run: it has root tasks" in result.output
        assert root_runner._helper is None
        # not recorded as a failed run, so the tray keeps showing it as waiting
        rows = {row[1]: row[3] for row in tray_status.read_status()["groups"]}
        assert rows["rootg"] == "waiting"

    def test_a_refused_sudo_is_not_asked_again(self, sb_home, run, monkeypatch):
        sb_home.write_tasks([task("a", "true", root=True), task("b", "true", root=True)])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["a", "b"]}])
        monkeypatch.setattr(root_runner, "SUDO", ["false", "--"])  # sudo that always refuses

        result = run("group", "run", "g")

        assert result.output.count("Root tasks: sudo asks once") == 1  # sudo started for a, not again for b
        assert "sudo did not give root" in result.output and "sudo refused earlier" in result.output

    def test_root_commands_get_only_the_tasks_own_variables(self, sb_home, monkeypatch):
        monkeypatch.setenv("USER_ONLY", "x")
        run_info = prepare_run(task("t", root=True, env={"MINE": "${USER_ONLY}-1"}))
        assert run_info["env"] == {"MINE": "x-1"} and run_info["root"] is True
        assert "USER_ONLY" in prepare_run(task("t"))["env"]


class TestWaitingNotOverdue:
    def _ran_long_ago(self, sb_home, run):
        run("group", "run", "plaing")
        run("run-root", "rootg", input="y\n")
        path = next((sb_home.path / "runtime" / "groups").glob("runtime_*.yaml"))
        state = yaml.safe_load(path.read_text())
        for name in ("plaing", "rootg"):
            state["groups"][name]["last_run"] = format_timestamp(datetime(2020, 1, 1))
        path.write_text(yaml.dump(state))

    def test_status_shows_waiting_and_run_overdue_leaves_it_alone(self, sb_home, run):
        root_home(sb_home)
        self._ran_long_ago(sb_home, run)

        status = run("status")
        assert status.exit_code == 1 and "needs root: was due" in status.output

        result = run("run-overdue")
        assert "Catching up: plaing" in result.output and "rootg" not in result.output

    def test_a_root_group_that_never_ran_is_waiting(self, sb_home):
        root_home(sb_home)
        result = tray_status.read_status()
        rows = {row[1]: row[3] for row in result["groups"]}
        assert rows == {"plaing": "never", "rootg": "waiting"}
        assert result["colour"] == "yellow" and "1 waiting" in result["summary"]

    def test_run_overdue_with_names_runs_only_those(self, sb_home, run):
        root_home(sb_home)
        sb_home.write_groups(
            [
                {"name": "a", "description": "d", "tasks": ["plain"], "schedule": "*/15 * * * *"},
                {"name": "b", "description": "d", "tasks": ["plain"], "schedule": "*/15 * * * *"},
            ]
        )
        run("group", "run", "a")
        run("group", "run", "b")
        path = next((sb_home.path / "runtime" / "groups").glob("runtime_*.yaml"))
        state = yaml.safe_load(path.read_text())
        for name in ("a", "b"):
            state["groups"][name]["last_run"] = format_timestamp(datetime.now() - timedelta(days=1))
        path.write_text(yaml.dump(state))

        result = run("run-overdue", "b")

        assert "Catching up: b" in result.output and "Catching up: a" not in result.output


class TestExport:
    def test_export_refuses_root_groups(self, sb_home, run):
        root_home(sb_home)
        result = run("export-cron", "rootg")
        assert result.exit_code == 1 and "run-root rootg" in result.output
        assert run("export-systemd", "rootg", "--user").exit_code == 1

    def test_export_all_skips_root_groups(self, sb_home, run):
        root_home(sb_home)
        result = run("export-cron", "--all")
        assert result.exit_code == 0 and "Skipped rootg" in result.output and "group run plaing" in result.output
        assert "group run rootg" not in result.output


class TestValidate:
    @pytest.mark.parametrize(
        "command, warns",
        [
            ("sudo ls", True),
            ("ls | sudo tee /x", True),
            ("/usr/bin/sudo -u n ls", True),
            ("sudo -n ls", False),
            ("sudo -u root -n ls", False),
            ("sudo -nu root ls", False),
            ("sudo --non-interactive ls", False),
            ("pseudo ls", False),
        ],
    )
    def test_prompting_sudo(self, command, warns):
        assert prompting_sudo(command) is warns

    def test_validate_warns_about_sudo_and_rejects_a_text_root(self, sb_home, run):
        sb_home.write_tasks([task("a", "sudo ls"), task("b", root="yes")])
        result = run("validate")
        assert "runs sudo without -n" in result.output
        assert "'root' must be true or false" in result.output and result.exit_code != 0


class TestTerminalCommand:
    def _script(self, argv):
        assert argv[-3:-1] == ["sh", "-c"]
        return argv[-1]

    def test_tray_terminal_template(self, sb_home):
        sb_home.write_settings({"tray": {"terminal": "wezterm start -- {command} --extra"}})
        argv = tray_status.terminal_command(["run-root", "g"])
        assert argv[:3] == ["wezterm", "start", "--"] and argv[-1] == "--extra"
        assert "run-root g;" in argv[-2] and f"SIGNALBOX_HOME={sb_home.path}" in argv[-2]

    def test_template_without_placeholder_appends(self, sb_home):
        sb_home.write_settings({"tray": {"terminal": "foot --title sb"}})
        argv = tray_status.terminal_command(["run-overdue"])
        assert argv[:3] == ["foot", "--title", "sb"] and "Press Enter" in self._script(argv)

    def test_falls_back_to_TERMINAL_then_known_terminals(self, sb_home, monkeypatch):
        monkeypatch.setattr(tray_status.platform, "system", lambda: "Linux")
        installed = {"alacritty", "xterm"}
        monkeypatch.setattr(tray_status.shutil, "which", lambda name: name if name in installed else None)
        monkeypatch.setenv("TERMINAL", "xterm")
        assert tray_status.terminal_command(["run-root"])[:2] == ["xterm", "-e"]
        monkeypatch.delenv("TERMINAL")
        assert tray_status.terminal_command(["run-root"])[:2] == ["alacritty", "-e"]
        installed.clear()
        assert tray_status.terminal_command(["run-root"]) is None
