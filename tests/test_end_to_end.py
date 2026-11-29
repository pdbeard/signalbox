"""
End-to-end CLI tests against a real signalbox home on disk.

Unlike the unit tests, nothing here is mocked: commands run through the
top-level `cli` group, real shell commands execute, and assertions are made
on the files signalbox writes. Each test gets its own SIGNALBOX_HOME via the
sb_home fixture.
"""

import os
import signal
import subprocess
import sys
import time
from datetime import datetime

import pytest
import yaml
from click.testing import CliRunner

from signalbox.cli import cli
from signalbox.helpers import format_timestamp
from signalbox.runtime import set_tray_setting


@pytest.fixture
def run():
    runner = CliRunner()

    def invoke(*args, **kwargs):
        return runner.invoke(cli, list(args), catch_exceptions=False, **kwargs)

    return invoke


def task(name, command="echo ok", **extra):
    return {"name": name, "description": f"{name} task", "command": command, **extra}


def runtime(sb_home, kind):
    """Merge all runtime files of one kind ('tasks' or 'groups') into a dict."""
    merged = {}
    for path in (sb_home.path / "runtime" / kind).glob("runtime_*.yaml"):
        merged.update(yaml.safe_load(path.read_text())[kind])
    return merged


class TestTaskRun:
    def test_alert_on_first_run_does_not_break_output(self, sb_home, run):
        sb_home.write_tasks([task("disk", "echo DISK FULL", alerts=[{"pattern": "FULL", "message": "full"}])])

        result = run("task", "run", "disk")

        assert result.exit_code == 0, result.output
        assert "DISK FULL" in result.output
        assert run("log", "show", "disk").exit_code == 0
        assert (sb_home.path / "logs" / "disk" / "alerts" / "alerts.jsonl").exists()

    def test_failure_exits_1_and_records_state(self, sb_home, run):
        sb_home.write_tasks([task("bad", "exit 3")])

        result = run("task", "run", "bad")

        assert result.exit_code == 1
        assert runtime(sb_home, "tasks")["bad"]["last_status"] == "failed"
        assert "Return code: 3" in sb_home.logs("bad")[0].read_text()

    def test_timeout_is_logged_and_recorded(self, sb_home, run):
        sb_home.write_tasks([task("slow", "sleep 5", timeout=1)])

        result = run("task", "run", "slow")

        assert result.exit_code == 4
        assert "timed out" in result.output
        log = sb_home.logs("slow")[0].read_text()
        assert "Return code: -15" in log and "[TIMED OUT" in log  # stopped by SIGTERM within the grace period
        assert runtime(sb_home, "tasks")["slow"]["last_status"] == "failed"

    def test_timeout_still_checks_alerts_on_partial_output(self, sb_home, run):
        alert = {"pattern": "disk full", "message": "Disk full", "severity": "critical"}
        sb_home.write_tasks([task("hang", "echo CRITICAL: disk full; sleep 5", timeout=1, alerts=[alert])])

        assert run("task", "run", "hang").exit_code == 4
        assert "Disk full" in (sb_home.path / "logs" / "hang" / "alerts" / "alerts.jsonl").read_text()

    def test_preview_shows_this_runs_log_not_the_newest_file(self, sb_home, run):
        # Stands in for a cron run of the same task that finished meanwhile: a log with a newer mtime
        other = sb_home.path / "logs" / "t" / f"{format_timestamp(datetime(2099, 1, 1))}.log"
        sb_home.write_tasks([task("t", f"echo mine; echo other > '{other}'; touch -t 209901010000 '{other}'")])

        result = run("task", "run", "t")

        assert result.exit_code == 0, result.output
        assert "mine" in result.output

    def test_undecodable_output_is_logged_not_fatal(self, sb_home, run):
        sb_home.write_tasks([task("binout", r"printf 'ok \377 done\n'")])

        result = run("task", "run", "binout")

        assert result.exit_code == 0, result.output
        log = sb_home.logs("binout")[0].read_bytes().decode("utf-8")
        assert "ok � done" in log

    def test_run_all_continues_past_a_nameless_task(self, sb_home, run):
        sb_home.write_tasks([{"description": "no name", "command": "echo x"}, task("after")])

        result = run("task", "run", "--all")

        assert result.exit_code == 1
        assert runtime(sb_home, "tasks")["after"]["last_status"] == "success"

    def test_run_all_fails_when_a_task_file_does_not_load(self, sb_home, run):
        sb_home.write_tasks([task("a")])
        (sb_home.config_dir / "tasks" / "backup.yaml").write_text("tasks:\n- {name: backup, command: x\n")

        result = run("task", "run", "--all")

        assert result.exit_code == 1
        assert "backup.yaml" in result.output
        assert runtime(sb_home, "tasks")["a"]["last_status"] == "success"

    def test_run_names_the_broken_file_of_a_missing_task(self, sb_home, run):
        sb_home.write_tasks([task("a")])
        (sb_home.config_dir / "tasks" / "backup.yaml").write_text("tasks:\n- {name: backup, command: x\n")

        result = run("task", "run", "backup")

        assert result.exit_code == 3
        assert "backup.yaml" in result.output

    def test_run_all_reports_non_mapping_entry(self, sb_home, run):
        sb_home.write_tasks(["just a string", task("after")])

        result = run("task", "run", "--all")

        assert result.exit_code == 1
        # The table wraps the error column, so check both halves of the message
        assert "Task entry must be" in result.output and "mapping, got str" in result.output
        assert runtime(sb_home, "tasks")["after"]["last_status"] == "success"

    def test_each_run_gets_its_own_log_whatever_the_old_format_setting(self, sb_home, run):
        """logging.timestamp_format is gone: a coarse value used to make runs share one log file."""
        sb_home.write_settings({"logging": {"timestamp_format": "%Y"}})
        sb_home.write_tasks([task("a")])

        run("task", "run", "a", "-q")
        run("task", "run", "a", "-q")

        assert len(sb_home.logs("a")) == 2

    def test_invalid_task_is_rejected_before_running(self, sb_home, run):
        sb_home.write_tasks([{"name": "nocmd", "description": "missing command"}])

        result = run("task", "run", "nocmd")

        assert result.exit_code == 2
        assert "missing 'command'" in result.output
        assert sb_home.logs("nocmd") == []

    def test_path_traversal_task_name_is_rejected(self, sb_home, run):
        sb_home.write_tasks([task("../../escaped")])

        result = run("task", "run", "../../escaped")

        assert result.exit_code == 2
        assert "invalid" in result.output.lower()
        assert not (sb_home.path.parent / "escaped").exists()


class TestGroupRun:
    def test_all_success_exits_0(self, sb_home, run):
        sb_home.write_tasks([task("a"), task("b")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["a", "b"]}])

        result = run("group", "run", "g")

        assert result.exit_code == 0, result.output
        assert runtime(sb_home, "groups")["g"]["last_status"] == "success"

    def test_stop_on_error_skips_and_exits_1(self, sb_home, run):
        sb_home.write_tasks([task("a"), task("b")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["a", "b"], "stop_on_error": True}])
        assert run("group", "run", "g").exit_code == 0  # b now has a stale "success"

        sb_home.write_tasks([task("a", "false"), task("b")])
        result = run("group", "run", "g")

        assert result.exit_code == 1
        assert "skipped" in result.output
        group_state = runtime(sb_home, "groups")["g"]
        assert group_state["last_status"] == "failed"
        assert group_state["tasks_successful"] == 0

    def test_parallel_group_records_every_task(self, sb_home, run):
        names = [f"t{i}" for i in range(8)]
        sb_home.write_tasks([task(n) for n in names])
        sb_home.write_groups([{"name": "p", "description": "d", "tasks": names, "execution": "parallel"}])

        assert run("group", "run", "p").exit_code == 0
        assert sorted(runtime(sb_home, "tasks")) == names

    def test_ctrl_c_kills_running_parallel_tasks(self, sb_home):
        pid_files = [sb_home.path / f"{n}.pid" for n in ("a", "b")]
        sb_home.write_tasks([task(f.stem, f"echo $$ > '{f}'; exec sleep 30") for f in pid_files])
        sb_home.write_groups([{"name": "p", "description": "d", "tasks": ["a", "b"], "execution": "parallel"}])
        proc = subprocess.Popen([sys.executable, "-m", "signalbox", "group", "run", "p"], stdout=subprocess.DEVNULL)
        try:
            deadline = time.time() + 10
            while not all(f.exists() and f.read_text().strip() for f in pid_files):
                assert time.time() < deadline, "tasks did not start"
                time.sleep(0.05)
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=10)  # would hang ~30 s if the sleeps survived
        finally:
            proc.kill()
        for f in pid_files:
            with pytest.raises(ProcessLookupError):
                os.kill(int(f.read_text()), 0)

    def test_list_shows_dict_schedule_as_cron_text(self, sb_home, run):
        sb_home.write_tasks([task("a")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["a"], "schedule": {"cron": "0 2 * * *"}}])

        result = run("group", "list")

        assert "daily at 02:00" in result.output and "cron" not in result.output

    def test_missing_task_reference_runs_nothing(self, sb_home, run):
        sb_home.write_tasks([task("a")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["a", "ghost"]}])

        result = run("group", "run", "g")

        assert result.exit_code == 2
        assert "ghost" in result.output
        assert sb_home.logs("a") == []
        assert runtime(sb_home, "groups")["g"]["last_status"] == "failed"  # so the tray shows it as failed


class TestCatalog:
    def _write_catalog_task(self, sb_home):
        catalog = sb_home.config_dir / "catalog" / "tasks"
        catalog.mkdir(parents=True)
        (catalog / "demo.yaml").write_text(yaml.dump({"tasks": [task("demo_task")]}))

    def test_catalog_not_loaded_by_default(self, sb_home, run):
        sb_home.write_tasks([task("mine")])
        self._write_catalog_task(sb_home)

        result = run("task", "list")

        assert "mine" in result.output
        assert "demo_task" not in result.output

    def test_catalog_loaded_when_enabled(self, sb_home, run):
        sb_home.write_settings({"include_catalog": True})
        sb_home.write_tasks([task("mine")])
        self._write_catalog_task(sb_home)

        assert "demo_task" in run("task", "list").output


class TestValidate:
    def test_quoted_false_stop_on_error_is_refused(self, sb_home, run):
        """'false' in quotes is a string, which Python treats as true, so it used to stop the group."""
        sb_home.write_tasks([task("bad", "exit 1"), task("good")])
        sb_home.write_groups([{"name": "g", "description": "d", "stop_on_error": "false", "tasks": ["bad", "good"]}])

        result = run("group", "run", "g")

        assert result.exit_code == 2
        assert "'stop_on_error' must be true or false" in result.output
        assert sb_home.logs("good") == []

    def test_untyped_settings_are_reported(self, sb_home, run):
        sb_home.write_settings({"execution": {"max_parallel_workers": 0}, "tray": {"poll_interval": 0}})
        sb_home.write_tasks([task("a", alerts=[{"pattern": "x", "message": "m", "notify": "false"}])])

        result = run("validate")

        assert result.exit_code == 2
        for message in ("max_parallel_workers must be", "poll_interval must be", "'notify' must be true or false"):
            assert message in " ".join(result.output.split()), message

    def test_valid_config(self, sb_home, run):
        sb_home.write_tasks([task("a")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["a"], "schedule": "0 * * * *"}])

        result = run("validate")

        assert result.exit_code == 0, result.output
        assert "Configuration is valid" in result.output

    def test_errors_are_reported_per_file(self, sb_home, run):
        sb_home.write_tasks([task("a", alerts=[{"pattern": "[bad", "message": "m"}])], filename="broken.yaml")
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["a", "ghost"], "execution": "sideways"}])

        result = run("validate")

        assert result.exit_code == 2
        assert "broken.yaml" in result.output
        assert "invalid regex pattern" in result.output
        assert "non-existent task 'ghost'" in result.output
        assert "invalid execution mode" in result.output

    def test_dotfiles_are_ignored_like_the_loader(self, sb_home, run):
        sb_home.write_tasks([task("a")])
        (sb_home.config_dir / "tasks" / ".a.yaml.swp.yaml").write_text("not: [valid")

        assert run("validate").exit_code == 0


class TestExport:
    def test_systemd_export(self, sb_home, run):
        sb_home.write_tasks([task("a")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["a"], "schedule": "*/10 * * * 1-5"}])

        result = run("export-systemd", "g")

        assert result.exit_code == 0, result.output
        unit_dir = sb_home.path / "systemd" / "g"
        service = (unit_dir / "signalbox-g.service").read_text()
        assert " group run g" in service
        assert f"SIGNALBOX_HOME={sb_home.path}" in service
        assert "OnCalendar=Mon..Fri *-*-* *:0/10:00" in (unit_dir / "signalbox-g.timer").read_text()

    def test_cron_export_keeps_multiline_description_commented(self, sb_home, run):
        sb_home.write_tasks([task("a")])
        sb_home.write_groups([{"name": "g", "description": "line one\nline two", "tasks": ["a"], "schedule": "@daily"}])

        assert run("export-cron", "g").exit_code == 0
        lines = (sb_home.path / "cron" / "g" / "g.cron").read_text().splitlines()
        assert lines[0] == "# line one line two"
        assert len(lines) == 2

    def test_export_failure_exits_1(self, sb_home, run):
        sb_home.write_tasks([task("a")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["a"]}])

        assert run("export-cron", "g").exit_code == 1  # no schedule
        assert run("export-systemd", "missing").exit_code == 1


class TestLogs:
    def test_today_and_since_together_are_rejected(self, sb_home, run):
        sb_home.write_tasks([task("a")])
        run("task", "run", "a")

        result = run("log", "list", "--today", "--since", "2020-01-01")

        assert result.exit_code == 2 and "not both" in result.output

    def test_bracketed_output_is_shown_literally(self, sb_home, run):
        """Rich must not read task output or descriptions as markup ('[/x]' used to crash log list)."""
        sb_home.write_tasks([task("cp", "echo synced to [/mnt/backup]", description="copy [red]files[/red]")])
        run("task", "run", "cp", "-q")

        for args in (("log", "list"), ("log", "list", "-v")):
            result = run(*args)
            assert result.exit_code == 0, result.output
            assert "[/mnt/backup]" in result.output
        assert "copy [red]files[/red]" in run("list").output

    def test_clear_all_asks_first(self, sb_home, run):
        sb_home.write_tasks([task("a")])
        run("task", "run", "a", "-q")

        assert run("log", "clear", "--all", input="n\n").exit_code == 0
        assert len(sb_home.logs("a")) == 1

        assert run("log", "clear", "--all", input="y\n").exit_code == 0
        assert sb_home.logs("a") == []

    def test_clear_task_also_clears_its_alerts(self, sb_home, run):
        sb_home.write_tasks([task("a", "echo FAIL", alerts=[{"pattern": "FAIL", "message": "failed"}])])
        run("task", "run", "a", "-q")
        assert "failed" in run("alerts", "a").output

        assert run("log", "clear", "--task", "a").exit_code == 0
        assert sb_home.logs("a") == []
        assert "No alerts found" in run("alerts", "a").output

    def test_list_filters_by_status_with_limit(self, sb_home, run):
        sb_home.write_tasks([task("good"), task("bad", "false")])
        for _ in range(3):
            run("task", "run", "good", "-q")
        run("task", "run", "bad", "-q")

        result = run("log", "list", "--failed", "--last", "5")

        assert "Total: 1 log(s)" in result.output
        assert "bad" in result.output

    def test_tail_no_follow(self, sb_home, run):
        sb_home.write_tasks([task("a", "echo tail-me")])
        run("task", "run", "a", "-q")

        result = run("log", "tail", "a", "--no-follow")

        assert result.exit_code == 0
        assert "tail-me" in result.output


class TestCheckPermissions:
    def test_clean_home_passes(self, sb_home, run):
        sb_home.write_tasks([task("a")])
        for root, dirs, files in os.walk(sb_home.path):
            os.chmod(root, 0o700)
            for f in files:
                os.chmod(os.path.join(root, f), 0o600)

        result = run("config", "check-permissions")

        assert result.exit_code == 0, result.output

    def test_writable_global_config_and_task_dir_are_flagged(self, sb_home, run):
        sb_home.write_tasks([task("a")])
        os.chmod(sb_home.path, 0o700)
        os.chmod(sb_home.config_dir / "signalbox.yaml", 0o666)
        os.chmod(sb_home.config_dir / "tasks", 0o777)

        result = run("config", "check-permissions")

        assert result.exit_code == 1
        assert "signalbox.yaml" in result.output
        assert "Task directory" in result.output


class TestTaskEnvironment:
    def test_default_working_directory_is_signalbox_home(self, sb_home, run, tmp_path, monkeypatch):
        sb_home.write_tasks([task("where", "pwd -P")])
        monkeypatch.chdir(tmp_path)  # where the user happens to be must not matter

        result = run("task", "run", "where")

        assert result.exit_code == 0
        assert os.path.realpath(sb_home.path) in result.output

    def test_task_cwd_relative_to_home(self, sb_home, run):
        (sb_home.path / "work").mkdir()
        sb_home.write_tasks([task("where", "pwd -P", cwd="work")])

        result = run("task", "run", "where")

        assert os.path.realpath(sb_home.path / "work") in result.output

    def test_missing_cwd_is_an_error(self, sb_home, run):
        sb_home.write_tasks([task("where", "pwd", cwd="does-not-exist")])

        result = run("task", "run", "where")

        assert result.exit_code == 2
        assert "does not exist" in result.output

    def test_stdin_is_not_inherited(self, sb_home, run):
        sb_home.write_tasks([task("reader", "read line || echo no-stdin")])

        result = run("task", "run", "reader", input="SECRET\n")

        assert "no-stdin" in result.output
        assert "SECRET" not in sb_home.logs("reader")[0].read_text()


class TestRunTimeValidation:
    def test_missing_description_still_runs(self, sb_home, run):
        sb_home.write_tasks([{"name": "nodesc", "command": "echo ran"}])

        result = run("task", "run", "nodesc")

        assert result.exit_code == 0
        assert "ran" in result.output
        assert run("validate").exit_code == 2  # still reported by validate

    def test_alerts_mapping_is_rejected_before_running(self, sb_home, run):
        # 'alerts:' written as a mapping instead of a list (missing '-')
        sb_home.write_tasks([task("a", "touch ran", alerts={"pattern": "x", "message": "m"})])

        result = run("task", "run", "a")

        assert result.exit_code == 2
        assert "alerts field must be a list" in result.output
        assert not (sb_home.path / "ran").exists()

    def test_bad_alert_pattern_does_not_block_run(self, sb_home, run):
        sb_home.write_tasks([task("a", "echo ok", alerts=[{"pattern": "[bad", "message": "m"}])])

        result = run("task", "run", "a")

        assert result.exit_code == 0
        assert "Invalid alert pattern" in result.output


class TestLogRotation:
    def test_size_rotation_keeps_logs_within_limit(self, sb_home, run):
        # ~0.4 MB of output per run with a 1 MB limit: at most 2-3 logs survive
        sb_home.write_tasks([task("big", "yes x | head -c 400000", log_limit={"type": "size", "value": 1})])

        for _ in range(6):
            run("task", "run", "big", "-q")

        logs = sb_home.logs("big")
        assert 1 <= len(logs) <= 3
        assert sum(p.stat().st_size for p in logs) <= 1024 * 1024

    def test_validate_rejects_unknown_log_limit_type(self, sb_home, run):
        sb_home.write_tasks([task("a", log_limit={"type": "megabytes", "value": 1})])

        result = run("validate")

        assert result.exit_code == 2
        assert "log_limit type must be one of count, age, size" in result.output


class TestConfigOption:
    def test_config_file_selects_its_home(self, sb_home, run, tmp_path, monkeypatch):
        monkeypatch.setenv("SIGNALBOX_HOME", str(tmp_path / "elsewhere"))
        sb_home.write_tasks([task("a")])

        result = run("--config", str(sb_home.config_dir / "signalbox.yaml"), "run", "a")

        assert result.exit_code == 0, result.output

    def test_config_file_outside_config_dir_is_rejected(self, sb_home, run, tmp_path):
        custom = tmp_path / "custom.yaml"
        custom.write_text("execution:\n  default_timeout: 77\n")

        result = run("--config", str(custom), "config", "show")

        assert result.exit_code == 2
        assert "expected <home>/config/signalbox.yaml" in result.output


class TestAlertRetention:
    def test_default_keeps_critical_alerts_for_90_days(self, sb_home, run):
        """Without an alerts.retention section the shipped per-severity defaults apply."""
        from datetime import datetime, timedelta
        import json

        from signalbox.helpers import format_timestamp

        sb_home.write_tasks([task("a")])
        alerts_dir = sb_home.path / "logs" / "a" / "alerts"
        alerts_dir.mkdir(parents=True)
        old = format_timestamp(datetime.now() - timedelta(days=60))
        (alerts_dir / "alerts.jsonl").write_text(
            json.dumps({"pattern": "p", "severity": "critical", "timestamp": old}) + "\n"
        )

        assert run("task", "run", "a").exit_code == 0
        assert old in (alerts_dir / "alerts.jsonl").read_text()


class TestAlertCooldown:
    def test_repeated_alert_notifies_once_within_cooldown(self, sb_home, run, monkeypatch):
        from signalbox import notifications

        sent = []
        monkeypatch.setattr(notifications, "send_notification", lambda **kw: sent.append(kw) or True)
        sb_home.write_settings({"alerts": {"notifications": {"enabled": True}}})
        sb_home.write_tasks(
            [task("disk", "echo FULL", alerts=[{"pattern": "FULL", "message": "full", "severity": "warning"}])]
        )

        for _ in range(3):
            run("task", "run", "disk", "-q")

        assert len(sent) == 1
        lines = (sb_home.path / "logs" / "disk" / "alerts" / "alerts.jsonl").read_text().splitlines()
        assert len(lines) == 3  # every occurrence is still recorded

    def test_cooldown_zero_notifies_every_run(self, sb_home, run, monkeypatch):
        from signalbox import notifications

        sent = []
        monkeypatch.setattr(notifications, "send_notification", lambda **kw: sent.append(kw) or True)
        sb_home.write_settings({"alerts": {"notifications": {"enabled": True, "cooldown_minutes": 0}}})
        sb_home.write_tasks(
            [task("disk", "echo FULL", alerts=[{"pattern": "FULL", "message": "full", "severity": "warning"}])]
        )

        for _ in range(3):
            run("task", "run", "disk", "-q")

        assert len(sent) == 3


class TestSystemdUnits:
    def _export(self, sb_home, run, *flags):
        sb_home.write_tasks([task("a")])
        sb_home.write_groups([{"name": "g", "description": "line one\nline two", "tasks": ["a"], "schedule": "@daily"}])
        assert run("export-systemd", "g", *flags).exit_code == 0
        return (sb_home.path / "systemd" / "g" / "signalbox-g.service").read_text()

    def test_system_unit_runs_as_exporting_user(self, sb_home, run):
        import getpass

        service = self._export(sb_home, run)

        assert f"User={getpass.getuser()}" in service
        assert "[Install]" not in service  # started by the timer
        assert "Description=signalbox - line one line two" in service

    def test_user_unit_has_no_user_directive(self, sb_home, run):
        service = self._export(sb_home, run, "--user")

        assert "User=" not in service


class TestAuditFixes:
    def test_tray_switch_overrides_yaml_without_rewriting_it(self, sb_home, run, monkeypatch):
        from signalbox import notifications
        from signalbox.runtime import save_tray_state

        yaml_before = (sb_home.config_dir / "signalbox.yaml").read_text()  # notifications disabled here
        save_tray_state({"alerts.notifications.enabled": True})
        sent = []
        monkeypatch.setattr(notifications, "send_notification", lambda **kw: sent.append(kw))
        alert = {"pattern": "FULL", "message": "full", "severity": "critical"}
        sb_home.write_tasks([task("disk", "echo FULL", alerts=[alert])])

        assert run("task", "run", "disk").exit_code == 0
        assert len(sent) == 1
        assert (sb_home.config_dir / "signalbox.yaml").read_text() == yaml_before

    def test_numeric_alert_pattern_matches_as_text(self, sb_home, run):
        sb_home.write_tasks([task("http", "echo got 404", alerts=[{"pattern": 404, "message": "not found"}])])

        result = run("task", "run", "http")

        assert result.exit_code == 0, result.output
        assert "not found" in (sb_home.path / "logs" / "http" / "alerts" / "alerts.jsonl").read_text()
        assert runtime(sb_home, "tasks")["http"]["last_status"] == "success"
        assert run("validate").exit_code == 0

    def test_fractional_count_limit_still_rotates(self, sb_home, run):
        sb_home.write_tasks([task("rot", log_limit={"type": "count", "value": 2.5})])

        for _ in range(4):
            assert run("task", "run", "-q", "rot").exit_code == 0

        assert len(sb_home.logs("rot")) == 2

    def test_list_survives_nameless_and_non_mapping_tasks(self, sb_home, run):
        sb_home.write_tasks([task("good"), {"command": "echo x"}, "not a mapping"])

        result = run("list")

        assert result.exit_code == 0, result.output
        assert "good" in result.output

    def test_preview_shows_this_runs_log_not_newest_file(self, sb_home, run):
        sb_home.write_tasks([task("t", "echo MINE")])
        log_dir = sb_home.path / "logs" / "t"
        log_dir.mkdir(parents=True)
        other = log_dir / "20990101_000000_000000.log"
        other.write_text("STDOUT:\nOTHER RUN\nSTDERR:\n")
        future = os.path.getmtime(other) + 100  # as if another process finished after this run
        os.utime(other, (future, future))

        result = run("task", "run", "t")

        assert "MINE" in result.output and "OTHER RUN" not in result.output

    def test_group_table_names_this_runs_log(self, sb_home, run):
        sb_home.write_tasks([task("a")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["a"]}])

        result = run("group", "run", "g")

        assert sb_home.logs("a")[0].name[:15] in result.output

    def test_validate_prints_names_with_brackets(self, sb_home, run):
        sb_home.write_tasks([task("[/fix] backup")])

        result = run("validate")

        assert result.exit_code == 2
        assert "Unexpected error" not in result.output
        assert "[/fix] backup" in result.output

    def test_ctrl_c_stops_parallel_group_and_its_tasks(self, sb_home, tmp_path):
        import signal
        import subprocess
        import sys
        import time

        pid_files = [tmp_path / f"{name}.pid" for name in ("a", "b")]
        sb_home.write_tasks([task(p.stem, f"echo $$ > {p}; exec sleep 30") for p in pid_files])
        sb_home.write_groups([{"name": "pg", "description": "d", "execution": "parallel", "tasks": ["a", "b"]}])
        proc = subprocess.Popen(
            [sys.executable, "-m", "signalbox", "group", "run", "pg"],
            env=dict(os.environ, SIGNALBOX_HOME=str(sb_home.path)),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.time() + 10
            while not all(p.exists() and p.read_text().strip() for p in pid_files) and time.time() < deadline:
                time.sleep(0.05)
            proc.send_signal(signal.SIGINT)
            assert proc.wait(timeout=10) == 130
        finally:
            proc.kill()

        time.sleep(0.5)
        for p in pid_files:
            with pytest.raises(ProcessLookupError):
                os.kill(int(p.read_text()), 0)


class TestGlobalSettingTypes:
    def test_sections_with_all_keys_commented_out_use_defaults(self, sb_home, run):
        # `retention:` / `default_log_limit:` with every child commented out load as None
        sb_home.write_settings({"alerts": {"retention": None}, "default_log_limit": None})
        sb_home.write_tasks([task("t", "echo hi", alerts=[{"pattern": "hi", "message": "m"}])])

        for _ in range(12):
            assert run("task", "run", "-q", "t").exit_code == 0

        assert len(sb_home.logs("t")) == 10  # default count limit still applies
        assert runtime(sb_home, "tasks")["t"]["last_status"] == "success"
        result = run("validate")
        assert result.exit_code == 0 and "Unexpected error" not in result.output

    @pytest.mark.parametrize(
        "settings, message",
        [
            ({"execution": {"default_timeout": "300"}}, "execution.default_timeout must be a"),
            ({"execution": {"default_timeout": True}}, "execution.default_timeout must be a"),
            # "5" * 1024 * 1024 used to build a million-digit string
            ({"logging": {"max_file_size_mb": "5"}}, "logging.max_file_size_mb must be a"),
            ({"execution": {"max_parallel_workers": "5"}}, "execution.max_parallel_workers must be a"),
            ({"execution": {"max_parallel_workers": 0}}, "execution.max_parallel_workers must be a"),
            ({"alerts": {"notifications": {"cooldown_minutes": "60"}}}, "cooldown_minutes must be a"),
            ({"alerts": {"retention": {"max_entries": "1000"}}}, "alerts.retention.max_entries must be a"),
            ({"alerts": {"retention": {"per_severity": {"critical": "90"}}}}, "per_severity.critical must be a"),
            ({"alerts": {"retention": 30}}, "alerts.retention must be a mapping"),
        ],
    )
    def test_bad_run_setting_is_an_error_everywhere(self, sb_home, run, settings, message):
        sb_home.write_settings(settings)
        alert = {"pattern": "ok", "message": "m", "severity": "critical"}
        sb_home.write_tasks([task("t", alerts=[alert])])
        sb_home.write_groups([{"name": "g", "description": "d", "execution": "parallel", "tasks": ["t"]}])

        for args in (("validate",), ("task", "run", "t"), ("group", "run", "g")):
            result = run(*args)
            assert result.exit_code == 2, (args, result.output)
            assert message in result.output and "Unexpected error" not in result.output

    def test_quoted_false_is_an_error_and_keeps_catalog_off(self, sb_home, run):
        sb_home.write_settings({"include_catalog": "false", "alerts": {"notifications": {"enabled": "false"}}})
        sb_home.write_tasks([task("mine")])
        (sb_home.config_dir / "catalog" / "tasks").mkdir(parents=True)
        sb_home._dump(sb_home.config_dir / "catalog" / "tasks" / "examples.yaml", {"tasks": [task("example")]})

        assert "example" not in run("list").output
        result = run("validate")
        assert result.exit_code == 2
        assert "include_catalog must be true or false" in result.output
        assert "alerts.notifications.enabled must be true or false" in result.output

    def test_tilde_in_path_settings_means_home(self, sb_home, run, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        sb_home.write_settings({"paths": {"log_dir": "~/sb-logs"}})
        sb_home.write_tasks([task("t")])

        assert run("task", "run", "t").exit_code == 0

        assert list((tmp_path / "sb-logs" / "t").glob("*.log"))
        assert not (sb_home.path / "~").exists()


class TestCommandInputEdges:
    def test_list_schedules_skips_non_mapping_groups(self, sb_home, run):
        sb_home.write_tasks([task("t")])
        sb_home.write_groups([5, {"name": "g", "description": "d", "tasks": ["t"], "schedule": "0 * * * *"}])

        result = run("list-schedules")

        assert result.exit_code == 0 and "0 * * * *" in result.output

    @pytest.mark.parametrize("args", [("log", "tail", "t", "-n", "-1", "--no-follow"), ("log", "list", "--last", "0")])
    def test_bad_counts_are_rejected_as_usage_errors(self, sb_home, run, args):
        sb_home.write_tasks([task("t")])

        result = run(*args)

        assert result.exit_code == 2 and "Unexpected error" not in result.output


class TestScheduleAndAlertFields:
    # 6 fields: cron would run "* cd ..." as the command; 61: crontab refuses the line; @often: no such macro
    @pytest.mark.parametrize("schedule", ["0 0 * * * *", {"every": "5m"}, "61 * * * *", "@often"])
    def test_export_cron_refuses_schedules_cron_would_misread(self, sb_home, run, schedule):
        sb_home.write_tasks([task("t")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["t"], "schedule": schedule}])

        result = run("export-cron", "g")

        assert result.exit_code == 1 and "schedule is invalid" in result.output
        assert not (sb_home.path / "cron" / "g").exists()
        assert run("validate").exit_code == 2

    def test_numeric_alert_severity_does_not_fail_the_run(self, sb_home, run):
        sb_home.write_tasks([task("t", "echo hi", alerts=[{"pattern": "hi", "message": "m", "severity": 1}])])

        assert run("task", "run", "t").exit_code == 0
        assert runtime(sb_home, "tasks")["t"]["last_status"] == "success"
        assert run("validate").exit_code == 2


class TestInitPermissions:
    def test_fresh_init_passes_check_permissions(self, isolate_signalbox_home, run, monkeypatch):
        from signalbox.config import reset_config

        home = isolate_signalbox_home / "home"
        monkeypatch.setenv("SIGNALBOX_HOME", str(home))
        reset_config()

        assert run("init").exit_code == 0
        result = run("config", "check-permissions")

        assert result.exit_code == 0, result.output
        assert os.stat(home).st_mode & 0o077 == 0

    def test_reinit_backup_is_private(self, sb_home, run):
        sb_home.write_tasks([task("t")])

        assert run("init", input="y\n").exit_code == 0

        (backup,) = sb_home.path.parent.glob(f"{sb_home.path.name}.backup.*")
        assert os.stat(backup).st_mode & 0o077 == 0


class TestTrayNotificationSwitch:
    @pytest.mark.parametrize("tray_switch, expect_sent", [(None, 1), (False, 0)])
    def test_switch_mutes_group_failure_summaries(self, sb_home, run, monkeypatch, tray_switch, expect_sent):
        from signalbox import notifications
        from signalbox.runtime import save_tray_state

        sb_home.write_settings({"group_notifications": {"enabled": True}})
        if tray_switch is not None:
            save_tray_state({"group_notifications.enabled": tray_switch})
        sent = []
        monkeypatch.setattr(notifications, "send_notification", lambda *a, **k: sent.append(a))
        sb_home.write_tasks([task("bad", "exit 1")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["bad"]}])

        assert run("group", "run", "g").exit_code == 1
        assert len(sent) == expect_sent


class TestStatus:
    def test_exit_code_follows_the_tray_colour(self, sb_home, run):
        sb_home.write_tasks([task("ok"), task("bad", "exit 1")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["ok"], "schedule": "*/15 * * * *"}])

        result = run("status")
        assert result.exit_code == 0 and "signalbox: Nothing has run yet" in result.output

        run("group", "run", "g")
        assert run("status").exit_code == 0

        groups_file = next((sb_home.path / "runtime" / "groups").glob("runtime_*.yaml"))
        state = yaml.safe_load(groups_file.read_text())
        state["groups"]["g"]["last_run"] = format_timestamp(datetime.now().replace(year=2020))
        groups_file.write_text(yaml.dump(state))
        result = run("status")
        assert result.exit_code == 1 and "overdue" in result.output

        run("task", "run", "bad")
        result = run("status")
        assert result.exit_code == 2 and "signalbox: 1 failed" in result.output and "bad  failed" in result.output


class TestCronInstall:
    @pytest.fixture
    def crontab(self, tmp_path, monkeypatch):
        """A fake crontab command that keeps the table in a file."""
        table = tmp_path / "table"
        fake = tmp_path / "bin" / "crontab"
        fake.parent.mkdir()
        fake.write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = -l ]; then [ -f "{table}" ] || {{ echo "no crontab for you" >&2; exit 1; }}; cat "{table}";'
            f' else cat > "{table}"; fi\n'
        )
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
        return table

    def test_install_adds_then_replaces_and_keeps_other_jobs(self, sb_home, run, crontab):
        sb_home.write_tasks([task("t")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["t"], "schedule": "0 2 * * *"}])

        assert run("export-cron", "g", "--install").exit_code == 0
        crontab.write_text(crontab.read_text() + "5 4 * * * /usr/bin/other-job\n")
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["t"], "schedule": "0 3 * * *"}])
        result = run("export-cron", "g", "--install")

        assert result.exit_code == 0 and "Updated" in result.output
        lines = crontab.read_text().splitlines()
        # The group's line is replaced where it was; the other job is kept
        assert lines[1] == "5 4 * * * /usr/bin/other-job"
        assert len(lines) == 2 and lines[0].startswith("0 3 * * * ") and lines[0].endswith(" group run g")

    def test_unreadable_crontab_is_never_overwritten(self, sb_home, run, crontab, tmp_path):
        (tmp_path / "bin" / "crontab").write_text(
            f'#!/bin/sh\nif [ "$1" = -l ]; then echo "permission denied" >&2; exit 1; fi\ncat > "{crontab}"\n'
        )
        sb_home.write_tasks([task("t")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["t"], "schedule": "0 2 * * *"}])

        result = run("export-cron", "g", "--install")

        assert result.exit_code == 1 and "Cannot read your crontab" in result.output
        assert not crontab.exists()

    def test_no_cron_installed_points_to_systemd(self, sb_home, run, monkeypatch, tmp_path):
        monkeypatch.setenv("PATH", str(tmp_path / "empty"))
        sb_home.write_tasks([task("t")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["t"], "schedule": "0 2 * * *"}])

        result = run("export-cron", "g", "--install")

        assert result.exit_code == 1 and "cron is not installed" in result.output and "export-systemd" in result.output


class TestTaskEnv:
    def test_env_and_env_file_reach_the_command_in_order(self, sb_home, run):
        (sb_home.path / "app.env").write_text("# settings\nexport FROM_FILE=file\nBOTH=file\n")
        sb_home.write_tasks(
            [
                task(
                    "envtask",
                    'echo "$FROM_FILE $BOTH $INLINE"; echo "path=$PATH"',
                    env_file="app.env",
                    env={"BOTH": "inline", "INLINE": "${FROM_FILE}-x", "PATH": "/opt/tools/bin:${PATH}"},
                )
            ]
        )

        result = run("task", "run", "envtask")

        assert result.exit_code == 0, result.output
        assert "file inline file-x" in result.output  # env wins over env_file, and can use its values
        assert "path=/opt/tools/bin:" in result.output  # PATH extended, not replaced

    def test_env_file_values_are_masked_in_logs_but_alerts_still_match(self, sb_home, run):
        (sb_home.path / "secret.env").write_text('API_TOKEN="tok-123456"\n')
        alert = {"pattern": "tok-123456", "message": "token printed", "severity": "warning"}
        sb_home.write_tasks([task("leaky", 'echo "token is $API_TOKEN"', env_file="secret.env", alerts=[alert])])

        result = run("task", "run", "leaky")

        assert result.exit_code == 0, result.output
        log = sb_home.logs("leaky")[0].read_text()
        assert "tok-123456" not in log and "token is *****" in log
        assert "tok-123456" not in result.output  # the preview reads the masked log
        assert "token printed" in (sb_home.path / "logs" / "leaky" / "alerts" / "alerts.jsonl").read_text()

    def test_mask_lists_more_variables_to_hide(self, sb_home, run):
        # WEBHOOK_URL does not look secret by name, so only 'mask' hides it
        sb_home.write_tasks(
            [task("m", 'echo "url=$WEBHOOK_URL"', env={"WEBHOOK_URL": "https://hook/abc"}, mask=["WEBHOOK_URL"])]
        )

        assert run("task", "run", "m").exit_code == 0
        assert "url=*****" in sb_home.logs("m")[0].read_text()

    def test_ordinary_settings_stay_readable_and_secret_names_are_masked(self, sb_home, run):
        (sb_home.path / "app.env").write_text("BACKUP_DIR=/mnt/backup\nDB_PASSWORD=hunter22\n")
        sb_home.write_tasks([task("plain", 'echo "$BACKUP_DIR $DB_PASSWORD"', env_file="app.env")])

        assert run("task", "run", "plain").exit_code == 0
        assert "/mnt/backup *****" in sb_home.logs("plain")[0].read_text()

    def test_missing_env_file_fails_before_running(self, sb_home, run):
        sb_home.write_tasks([task("nofile", "touch ran", env_file="missing.env")])

        result = run("task", "run", "nofile")

        assert result.exit_code == 2 and "env_file not found" in result.output
        assert not (sb_home.path / "ran").exists()
        assert run("validate").exit_code == 2

    def test_invalid_env_is_rejected_by_validate_and_before_running(self, sb_home, run):
        sb_home.write_tasks([task("badenv", "true", env={"1BAD": "x", "FLAG": True})])

        result = run("task", "run", "badenv")

        assert result.exit_code == 2
        assert "env name '1BAD' is invalid" in result.output and "env FLAG must be text or a number" in result.output

    def test_check_permissions_warns_about_a_readable_env_file(self, sb_home, run):
        env_file = sb_home.path / "secret.env"
        env_file.write_text("TOKEN=abcd1234\n")
        env_file.chmod(0o644)
        sb_home.write_tasks([task("t", "true", env_file="secret.env")])

        result = run("config", "check-permissions")

        assert result.exit_code == 1 and "env_file of task 't'" in result.output


class TestGracefulStop:
    def test_timeout_lets_the_task_clean_up_after_sigterm(self, sb_home, run):
        marker = sb_home.path / "cleaned"
        sb_home.write_tasks([task("tidy", f"trap 'touch {marker}; exit 1' TERM; sleep 30 & wait", timeout=1)])

        result = run("task", "run", "tidy")

        assert result.exit_code == 4
        assert marker.exists()

    def test_task_that_ignores_sigterm_is_killed_after_the_grace_period(self, sb_home, run):
        sb_home.write_settings({"execution": {"stop_grace_seconds": 1}})
        sb_home.write_tasks([task("stubborn", "trap '' TERM; sleep 30 & wait; sleep 30", timeout=1)])

        start = time.monotonic()
        result = run("task", "run", "stubborn")

        assert result.exit_code == 4
        assert time.monotonic() - start < 8  # time limit + grace + margin, not 30 s
        assert "Return code: -9" in sb_home.logs("stubborn")[0].read_text()

    def test_grace_zero_kills_at_once(self, sb_home, run):
        marker = sb_home.path / "cleaned"
        sb_home.write_settings({"execution": {"stop_grace_seconds": 0}})
        sb_home.write_tasks([task("quick", f"trap 'touch {marker}' TERM; sleep 30 & wait", timeout=1)])

        assert run("task", "run", "quick").exit_code == 4
        assert not marker.exists()  # SIGKILL: no chance to clean up

    def test_invalid_grace_setting_is_rejected(self, sb_home, run):
        sb_home.write_settings({"execution": {"stop_grace_seconds": "soon"}})
        sb_home.write_tasks([task("t")])

        result = run("task", "run", "t")

        assert result.exit_code == 2 and "execution.stop_grace_seconds must be a number" in result.output


def _other_platform():
    from signalbox.helpers import current_platform

    return "linux" if current_platform() == "darwin" else "darwin"


def _start_in_background(name, ready_file):
    """Start `signalbox task run NAME` in another process and wait until its command has started."""
    proc = subprocess.Popen([sys.executable, "-m", "signalbox", "task", "run", name], stdout=subprocess.DEVNULL)
    deadline = time.time() + 10
    while not ready_file.exists():
        assert time.time() < deadline, "background task did not start"
        time.sleep(0.05)
    return proc


def _stop(proc):
    proc.send_signal(signal.SIGINT)
    proc.wait(timeout=15)


class TestRunIf:
    def test_failing_check_skips_counts_and_a_real_run_resets(self, sb_home, run):
        marker, flag = sb_home.path / "ran", sb_home.path / "ready"
        sb_home.write_tasks([task("cond", f"touch {marker}", run_if=f"test -e {flag}")])

        result = run("task", "run", "cond")
        assert result.exit_code == 0 and "skipped: run_if failed" in result.output
        assert not marker.exists()
        state = runtime(sb_home, "tasks")["cond"]
        assert state["last_status"] == "skipped" and state["consecutive_skips"] == 1
        assert sb_home.logs("cond") == []  # a skip writes no log file

        run("task", "run", "cond")
        assert runtime(sb_home, "tasks")["cond"]["consecutive_skips"] == 2

        flag.touch()
        assert run("task", "run", "cond").exit_code == 0 and marker.exists()
        assert "consecutive_skips" not in runtime(sb_home, "tasks")["cond"]

    def test_every_check_in_a_list_must_pass(self, sb_home, run):
        sb_home.write_tasks([task("two", "echo ran", run_if=["true", "false"])])

        result = run("task", "run", "two")

        assert result.exit_code == 0 and "run_if failed: false" in result.output

    def test_a_check_that_cannot_run_is_an_error_not_a_skip(self, sb_home, run):
        sb_home.write_tasks([task("typo", "echo ran", run_if="no_such_command_xyz")])

        result = run("task", "run", "typo")

        assert result.exit_code == 2 and "run_if check cannot run (exit 127)" in result.output

    def test_repeated_skips_turn_status_yellow(self, sb_home, run):
        sb_home.write_settings({"execution": {"skip_warn_after": 2}})
        sb_home.write_tasks([task("cond", "true", run_if="false")])

        run("task", "run", "cond")
        assert run("status").exit_code == 0  # one skip is fine

        run("task", "run", "cond")
        result = run("status")
        assert result.exit_code == 1 and "1 skipping" in result.output and "cond  skipped:" in result.output

    def test_skipped_task_does_not_fail_or_stop_a_group(self, sb_home, run):
        marker = sb_home.path / "second_ran"
        sb_home.write_tasks([task("cond", "true", run_if="false"), task("after", f"touch {marker}")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["cond", "after"], "stop_on_error": True}])

        result = run("group", "run", "g")

        assert result.exit_code == 0, result.output
        assert marker.exists()
        assert runtime(sb_home, "groups")["g"]["last_status"] == "success"

    def test_group_of_only_skipped_tasks_is_skipped_not_failed(self, sb_home, run):
        sb_home.write_tasks([task("cond", "true", run_if="false")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["cond"], "execution": "parallel"}])

        result = run("group", "run", "g")

        assert result.exit_code == 0 and "Skipped: cond" in result.output
        assert runtime(sb_home, "groups")["g"]["last_status"] == "skipped"

    def test_run_all_with_a_skip_succeeds(self, sb_home, run):
        sb_home.write_tasks([task("cond", "true", run_if="false"), task("ok")])

        result = run("task", "run", "--all")

        assert result.exit_code == 0 and "skipped" in result.output


class TestOverlap:
    def _long_task(self, sb_home, **extra):
        started = sb_home.path / "started"
        second = sb_home.path / "second"
        # The first run marks itself and sleeps; a run that starts while it sleeps only marks "second"
        command = f"if [ -e {started} ]; then touch {second}; else touch {started}; sleep 2; fi"
        sb_home.write_tasks([task("long", command, **extra)])
        return started, second

    def test_default_skips_a_run_while_the_last_one_is_still_going(self, sb_home, run):
        started, second = self._long_task(sb_home)
        proc = _start_in_background("long", started)
        try:
            result = run("task", "run", "long")
        finally:
            _stop(proc)

        assert result.exit_code == 0 and "skipped: already running" in result.output
        assert not second.exists()

    def test_allow_starts_a_second_copy(self, sb_home, run):
        started, second = self._long_task(sb_home, overlap="allow")
        proc = _start_in_background("long", started)
        try:
            result = run("task", "run", "long")
        finally:
            _stop(proc)

        assert result.exit_code == 0 and second.exists()

    def test_wait_runs_after_the_first_run_ends(self, sb_home, run):
        started, second = self._long_task(sb_home, overlap="wait")
        proc = _start_in_background("long", started)
        try:
            begin = time.monotonic()
            result = run("task", "run", "long")
            waited = time.monotonic() - begin
        finally:
            proc.wait(timeout=15)

        assert result.exit_code == 0 and second.exists()
        assert waited > 0.5  # it waited for the first run's sleep


class TestPlatforms:
    def test_task_for_another_platform_is_skipped_unrecorded_and_hidden(self, sb_home, run):
        sb_home.write_tasks([task("elsewhere", "touch ran", platforms=[_other_platform()]), task("here")])

        result = run("task", "run", "elsewhere")

        assert result.exit_code == 0 and "not for this platform" in result.output
        assert "elsewhere" not in runtime(sb_home, "tasks")
        run("task", "run", "here")
        assert "elsewhere" not in run("status").output


class TestRunConditionValidation:
    def test_bad_overlap_platforms_and_run_if_are_rejected(self, sb_home, run):
        sb_home.write_tasks([task("bad", "true", overlap="sometimes", platforms=["macos"], run_if=[])])

        result = run("task", "run", "bad")

        assert result.exit_code == 2
        for message in ("'overlap' must be one of", "'platforms' must be a list of", "'run_if' must be a command"):
            assert message in result.output


class TestSkipReviewFixes:
    def test_validate_ignores_the_env_file_of_a_task_for_another_platform(self, sb_home, run):
        sb_home.write_tasks([task("there", "true", platforms=[_other_platform()], env_file="/etc/nowhere/app.env")])

        assert run("validate").exit_code == 0

    def test_clearing_a_tasks_logs_keeps_its_lock_files(self, sb_home, run):
        sb_home.write_tasks([task("t")])
        run("task", "run", "t")
        lock = sb_home.path / "logs" / "t" / ".run.lock"
        assert lock.exists()

        assert run("log", "clear", "--task", "t").exit_code == 0

        assert lock.exists() and sb_home.logs("t") == []

    def test_group_where_nothing_ran_sends_no_notification(self, sb_home, run, monkeypatch):
        from signalbox import notifications

        sent = []
        monkeypatch.setattr(notifications, "send_notification", lambda *a, **k: sent.append(a) or True)
        sb_home.write_settings({"group_notifications": {"enabled": True, "on_failure_only": False}})
        sb_home.write_tasks([task("cond", "true", run_if="false")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["cond"]}])

        assert run("group", "run", "g").exit_code == 0
        assert sent == []


class TestCrontabSafetyAndCatchUp(TestCronInstall):
    """Uses the fake crontab of TestCronInstall."""

    def _groups(self, sb_home):
        sb_home.write_tasks([task("t")])
        sb_home.write_groups(
            [
                {"name": "a", "description": "d", "tasks": ["t"], "schedule": "0 * * * *"},
                {"name": "b", "description": "d", "tasks": ["t"], "schedule": "0 12 * * *"},
                {"name": "manual", "description": "d", "tasks": ["t"]},
            ]
        )

    def test_every_change_saves_a_backup_first_and_no_change_writes_nothing(self, sb_home, run, crontab):
        self._groups(sb_home)
        crontab.write_text("5 4 * * * /usr/bin/other-job\n")

        assert run("export-cron", "a", "--install").exit_code == 0
        backups = sorted((sb_home.path / "backups").glob("crontab-*.txt"))
        assert len(backups) == 1 and backups[0].read_text() == "5 4 * * * /usr/bin/other-job\n"
        assert oct(backups[0].stat().st_mode & 0o777) == "0o600"

        result = run("export-cron", "a", "--install")  # the same again: nothing to change
        assert "Nothing changed" in result.output
        assert len(list((sb_home.path / "backups").glob("crontab-*.txt"))) == 1

    def test_catch_up_line_follows_the_setting(self, sb_home, run, crontab):
        self._groups(sb_home)
        sb_home.write_settings({"scheduling": {"catch_up_minutes": 10}})
        assert run("export-cron", "a", "--install").exit_code == 0
        lines = crontab.read_text().splitlines()
        assert any(line.startswith("*/10 * * * * ") and line.endswith(" run-overdue") for line in lines)

        sb_home.write_settings({"scheduling": {"catch_up_minutes": 0}})
        result = run("export-cron", "a", "--install")
        assert result.exit_code == 0 and "Catch-up: off" in result.output
        assert not any("run-overdue" in line for line in crontab.read_text().splitlines())

    def test_all_installs_every_scheduled_group_and_drops_stale_ones(self, sb_home, run, crontab):
        self._groups(sb_home)
        home = sb_home.path
        crontab.write_text(
            "5 4 * * * /usr/bin/other-job\n"
            f"0 1 * * * cd {home} && SIGNALBOX_HOME={home} signalbox group run removed_group\n"
        )

        result = run("export-cron", "--all", "--install")

        assert result.exit_code == 0, result.output
        text = crontab.read_text()
        assert "/usr/bin/other-job" in text and "removed_group" not in text
        assert text.count(" group run a") == 1 and text.count(" group run b") == 1 and "group run manual" not in text

    def test_group_name_or_all_is_required(self, sb_home, run, crontab):
        self._groups(sb_home)
        assert run("export-cron").exit_code == 2
        assert run("export-cron", "a", "--all").exit_code == 2


class TestRunOverdue:
    def _set_last_run(self, sb_home, group, when):
        path = next((sb_home.path / "runtime" / "groups").glob("runtime_*.yaml"))
        state = yaml.safe_load(path.read_text())
        state["groups"][group]["last_run"] = format_timestamp(when)
        path.write_text(yaml.dump(state))

    def test_runs_only_the_groups_that_missed_their_time(self, sb_home, run):
        marker_late, marker_ok = sb_home.path / "late_ran", sb_home.path / "ok_ran"
        sb_home.write_tasks([task("late_task", f"touch {marker_late}"), task("ok_task", f"touch {marker_ok}")])
        sb_home.write_groups(
            [
                {"name": "late", "description": "d", "tasks": ["late_task"], "schedule": "*/15 * * * *"},
                {"name": "ontime", "description": "d", "tasks": ["ok_task"], "schedule": "0 0 1 1 *"},
                {"name": "never", "description": "d", "tasks": ["ok_task"], "schedule": "*/15 * * * *"},
            ]
        )
        run("group", "run", "late")
        run("group", "run", "ontime")
        marker_late.unlink()
        marker_ok.unlink()
        self._set_last_run(sb_home, "late", datetime(2020, 1, 1))  # missed many runs

        result = run("run-overdue")

        assert result.exit_code == 0, result.output
        assert "Catching up: late" in result.output and marker_late.exists()
        assert not marker_ok.exists()  # "ontime" is not due again; "never" has never run (not overdue)
        assert run("run-overdue").output.strip() == "No group is overdue."

    def test_exit_code_is_1_when_a_caught_up_group_fails(self, sb_home, run):
        sb_home.write_tasks([task("bad", "exit 1")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["bad"], "schedule": "*/15 * * * *"}])
        run("group", "run", "g")
        self._set_last_run(sb_home, "g", datetime(2020, 1, 1))

        result = run("run-overdue")

        assert result.exit_code == 1 and "1 group(s) failed: g" in result.output

    def test_invalid_catch_up_setting_is_rejected(self, sb_home, run):
        sb_home.write_settings({"scheduling": {"catch_up_minutes": 90}})
        sb_home.write_tasks([task("t")])

        assert run("validate").exit_code == 2


class TestCatchUpReviewFixes:
    def test_a_second_catch_up_waits_for_the_first(self, sb_home, run):
        import fcntl

        (sb_home.path / "runtime").mkdir(exist_ok=True)
        with open(sb_home.path / "runtime" / ".run-overdue.lock", "w") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # a catch-up "still running"
            result = run("run-overdue")

        assert result.exit_code == 0 and "A catch-up is already running." in result.output

    def test_backups_keep_the_newest_20_and_nothing_else_is_deleted(self, sb_home):
        from signalbox import exporters

        backups = sb_home.path / "backups"
        backups.mkdir()
        for day in range(1, 26):
            (backups / f"crontab-202601{day:02d}_000000_000000.txt").write_text("old\n")
        (backups / "notes.txt").write_text("mine\n")

        newest = exporters.backup_crontab(["0 * * * * job"])

        kept = sorted(p.name for p in backups.glob("crontab-*.txt"))
        assert len(kept) == 20 and kept[-1] == os.path.basename(newest)
        assert kept[0] == "crontab-20260107_000000_000000.txt"  # the 6 oldest were deleted
        assert (backups / "notes.txt").exists()


class TestFriendlierOutput:
    def test_history_lists_each_run_with_its_status(self, sb_home, run):
        sb_home.write_tasks([task("t", "echo fine"), task("bad", 'echo working; echo "boom: disk gone" >&2; exit 1')])
        run("task", "run", "t")
        run("task", "run", "bad")

        result = run("log", "history", "bad")

        assert result.exit_code == 0 and "failed" in result.output
        assert "boom: disk gone" in result.output  # a failed run's preview is its error line
        assert "Total: 1 log(s)" in result.output

    def test_typos_get_a_suggestion(self, sb_home, run):
        sb_home.write_tasks([task("hello")])
        sb_home.write_groups([{"name": "nightly", "description": "d", "tasks": ["helo"]}])

        assert "Did you mean 'hello'?" in run("task", "run", "helo").output
        assert "Did you mean 'nightly'?" in run("group", "run", "nightlly").output
        flat = " ".join(run("validate").output.replace("│", " ").split())  # ignore the panel's line wrapping
        assert "Did you mean 'hello'?" in flat

    def test_group_run_ends_with_its_result(self, sb_home, run):
        sb_home.write_tasks([task("ok"), task("bad", "exit 1")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["ok", "bad"]}])

        result = run("group", "run", "g")

        assert "Group g: partial (1 of 2 tasks succeeded)" in result.output
        assert "Task ok succeeded." in result.output and "Task bad failed." in result.output

    def test_yaml_mistake_gets_a_plain_tip(self, sb_home, run):
        (sb_home.config_dir / "tasks" / "bad.yaml").write_text(
            'tasks:\n  - name: x\n    command: echo "a: b"; exit 1\n'
        )

        assert "Tip: put the value in quotes" in " ".join(run("validate").output.replace("│", " ").split())

    def test_nothing_configured_points_to_init(self, isolate_signalbox_home, run):
        for args in (("list",), ("status",), ("group", "list"), ("list-schedules",)):
            result = run(*args)
            assert "No configuration found" in result.output and "signalbox init" in result.output, args
        assert run("status").exit_code == 3

    def test_list_schedules_says_when_in_words_and_when_next(self, sb_home, run):
        sb_home.write_tasks([task("t")])
        sb_home.write_groups([{"name": "g", "description": "d", "tasks": ["t"], "schedule": "0 2 * * *"}])

        result = run("list-schedules")

        assert "daily at 02:00" in result.output and "0 2 * * *" in result.output
        assert " 02:00" in result.output.split("daily at 02:00")[1]  # the NEXT RUN column

    def test_critical_alert_turns_status_red_and_warning_alert_turns_it_yellow(self, sb_home, run):
        crit = {"pattern": "9[0-9]%", "message": "Disk almost full", "severity": "critical"}
        warn = {"pattern": "DIRTY: [1-9]", "message": "Unsaved work", "severity": "warning"}
        sb_home.write_tasks([task("disk", "echo 95%", alerts=[crit]), task("repos", "echo DIRTY: 3", alerts=[warn])])
        run("task", "run", "repos")
        result = run("status")
        assert result.exit_code == 1 and "signalbox: 1 warning" in result.output
        assert "repos  Unsaved work" in result.output.split("Needs attention:")[1]  # the alert's own message

        run("task", "run", "disk")
        result = run("status")
        assert (
            result.exit_code == 2
            and "1 failed, 1 warning" in result.output
            and "disk  Disk almost full" in result.output
        )

        set_tray_setting("ignore_failures_before", int(time.time()) + 1)  # "Mark all as seen" in the tray
        result = run("status")
        assert result.exit_code == 0 and "1 warning alert" in result.output  # still shown on the row

    def test_config_show_prints_yaml(self, sb_home, run):
        sb_home.write_settings({"tray": {"enabled": True, "poll_interval": 30}})

        result = run("config", "show", "tray")

        assert "tray:\n  enabled: true\n  poll_interval: 30" in result.output


class TestListOutput:
    def test_piped_list_keeps_full_descriptions(self, sb_home, run):
        long = "Check that every backup of the database finished and its copy is on the NAS"
        sb_home.write_tasks([task("backup-check", "true", description=long)])

        output = run("list").output  # CliRunner output is not a terminal

        # Wrapped over several rows (other cells sit between the pieces), but nothing is cut off
        assert "…" not in output and all(word in output for word in long.split())

    def test_status_colours_keep_never_run_and_skipped_neutral(self):
        from signalbox.cli_output import status_colour

        assert status_colour("never run") == "dim" and status_colour("skipped") == "dim"
        assert status_colour("failed") == "red" and status_colour("something odd") == "yellow"
