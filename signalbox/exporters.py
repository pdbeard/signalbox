# Export functionality for systemd and cron

import getpass
from datetime import datetime
import os
import shlex
import shutil
import subprocess
import sys

from .config import get_config_value, find_config_home, resolve_path
from .cron import schedule_error
from .exceptions import SignalboxError
from .helpers import is_valid_name, format_timestamp

CRON_MACROS = {
    "@hourly": "hourly",
    "@daily": "daily",
    "@midnight": "daily",
    "@weekly": "weekly",
    "@monthly": "monthly",
    "@yearly": "yearly",
    "@annually": "yearly",
}
WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
# systemd orders the week Monday first.
SYSTEMD_WEEK = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


class ExportResult:
    """Container for export operation results."""

    def __init__(self, success=False, files=None, error=None):
        self.success = success
        self.files = files or []
        self.error = error


def validate_group_for_export(group, group_name):
    """Validate that a group can be exported.

    Returns:
            tuple: (is_valid, error_message)
    """
    if not group:
        return False, f"Group '{group_name}' not found"

    if not is_valid_name(group_name):
        return False, f"Group name {group_name!r} is not safe to use in file names"

    if "schedule" not in group:
        return False, f"Group '{group_name}' has no schedule defined. Add a 'schedule' field with a cron expression."

    error = schedule_error(get_schedule_string(group))
    if error:
        return False, f"Group '{group_name}' schedule is invalid: {error}"

    return True, None


def get_schedule_string(group):
    """Extract schedule string from group config.

    Supports both formats:
    - String: schedule: "0 * * * *"
    - Dict: schedule: { cron: "0 * * * *" }

    Args:
        group: Group configuration dict

    Returns:
        str: Cron schedule string
    """
    schedule = group.get("schedule")
    if isinstance(schedule, dict):
        return schedule.get("cron", "")
    return schedule or ""


def get_signalbox_command():
    """Determine the absolute command used to invoke signalbox from cron/systemd.

    Both run with a minimal PATH (pipx installs to ~/.local/bin, which cron
    does not search), and systemd requires an absolute ExecStart path, so the
    resolved path is used rather than a bare "signalbox".

    Returns:
            str: Shell-quoted command to invoke signalbox
    """
    signalbox_cmd = shutil.which("signalbox")
    if signalbox_cmd:
        return shlex.quote(os.path.abspath(signalbox_cmd))

    # Not on PATH (e.g. running from a source checkout): run the package module
    return f"{shlex.quote(sys.executable)} -m signalbox"


def get_task_dir():
    """Get the absolute path of the signalbox home that exported jobs should use.

    This is the same directory the current CLI invocation resolved, so
    SIGNALBOX_HOME, XDG_CONFIG_HOME and --config are honoured.
    """
    return os.path.abspath(find_config_home())


def _convert_cron_field(value, field, start):
    """Convert one numeric cron field to systemd calendar syntax.

    Args:
        value: Cron field text, e.g. "*", "*/5", "1-5", "0,30"
        field: Field name, used in error messages
        start: First value of the field, used for "*/N" (0 for minute/hour, 1 for day/month)
    """
    parts = []
    for item in value.split(","):
        if item == "*":
            parts.append("*")
        elif item.startswith("*/") and item[2:].isdigit():
            parts.append(f"{start}/{item[2:]}")
        elif "-" in item and "/" not in item:
            low, high = item.split("-", 1)
            if not (low.isdigit() and high.isdigit()):
                raise ValueError(f"unsupported {field} field '{value}'")
            parts.append(f"{low}..{high}")
        elif "/" in item and "-" not in item:
            base, step = item.split("/", 1)
            if not (base.isdigit() and step.isdigit()):
                raise ValueError(f"unsupported {field} field '{value}'")
            parts.append(item)
        elif item.isdigit():
            parts.append(item)
        else:
            raise ValueError(f"unsupported {field} field '{value}'")
    return ",".join(parts)


def _convert_cron_weekday(value):
    """Convert a cron day-of-week field to systemd syntax ('' means any day)."""
    if value == "*":
        return ""

    def name(day):
        if day.isdigit() and 0 <= int(day) <= 7:
            return WEEKDAYS[int(day)]
        if day[:3].capitalize() in WEEKDAYS:
            return day[:3].capitalize()
        raise ValueError(f"unsupported day-of-week field '{value}'")

    def cron_number(day):
        # Validate via name(); digits keep their value so 7 sorts after Saturday.
        return int(day) if day.isdigit() else WEEKDAYS.index(name(day))

    parts = []
    for item in value.split(","):
        if "/" in item:
            raise ValueError(f"unsupported day-of-week field '{value}'")
        if "-" in item:
            low, high = (cron_number(day) for day in item.split("-", 1))
            if low > high:
                raise ValueError(f"unsupported day-of-week field '{value}'")
            # cron's week starts on Sunday but systemd's starts on Monday, and
            # systemd rejects a range like Sun..Tue. Expand the range in
            # systemd's order and re-join consecutive days ('0-7' is every day).
            days = sorted({SYSTEMD_WEEK.index(WEEKDAYS[day]) for day in range(low, high + 1)})
            runs = []
            for day in days:
                if runs and day == runs[-1][1] + 1:
                    runs[-1][1] = day
                else:
                    runs.append([day, day])
            for first, last in runs:
                if first == last:
                    parts.append(SYSTEMD_WEEK[first])
                else:
                    parts.append(f"{SYSTEMD_WEEK[first]}..{SYSTEMD_WEEK[last]}")
        else:
            parts.append(name(item))
    return ",".join(parts)


def cron_to_oncalendar(cron_schedule):
    """Convert a cron expression to a systemd OnCalendar value.

    Supports the common cron syntax: *, numbers, lists, ranges, */N and N/M
    steps, weekday names and @hourly-style macros.

    Raises:
        ValueError: If the expression uses syntax that has no systemd equivalent
    """
    cron_schedule = cron_schedule.strip()
    # Same rule as validate and the tray first; the text conversion below only handles valid fields
    error = schedule_error(cron_schedule)
    if error:
        raise ValueError(error)
    if cron_schedule in CRON_MACROS:
        return CRON_MACROS[cron_schedule]

    fields = cron_schedule.split()
    if len(fields) != 5:
        raise ValueError(f"expected 5 cron fields, got {len(fields)} in '{cron_schedule}'")
    minute, hour, day, month, weekday = fields

    # cron fires when EITHER day-of-month or day-of-week matches if both are
    # restricted; systemd requires both, so the result would silently differ.
    if day != "*" and weekday != "*":
        raise ValueError("schedules restricting both day-of-month and day-of-week have no systemd equivalent")

    calendar = "*-{}-{} {}:{}:00".format(
        _convert_cron_field(month, "month", 1),
        _convert_cron_field(day, "day-of-month", 1),
        _convert_cron_field(hour, "hour", 0),
        _convert_cron_field(minute, "minute", 0),
    )
    weekday = _convert_cron_weekday(weekday)
    return f"{weekday} {calendar}" if weekday else calendar


def _unit_description(group, group_name):
    """Single-line description for a unit or cron file (a newline would start a new directive or cron line)."""
    return " ".join(str(group.get("description", group_name)).split())


def generate_systemd_service(group, group_name, user=False):
    """Generate systemd service file content.

    Args:
            group: Group configuration dict
            group_name: Name of the group
            user: True for a user unit (~/.config/systemd/user). A system unit
                  gets User= set to the exporting user, so tasks never run as root
                  and files in the signalbox home keep their owner.

    Returns:
            str: Service file content
    """
    task_dir = get_task_dir()
    signalbox_cmd = get_signalbox_command()
    run_as = "" if user else f"User={getpass.getuser()}\n"
    # network.target only exists in the system manager; a user unit would just ignore it
    after = "" if user else "After=network.target\n"

    # No [Install] section: the service is started by its timer, which is what gets enabled.
    return f"""[Unit]
Description=signalbox - {_unit_description(group, group_name)}
{after}
[Service]
Type=oneshot
{run_as}WorkingDirectory={task_dir}
Environment={shlex.quote(f"SIGNALBOX_HOME={task_dir}")}
ExecStart={signalbox_cmd} group run {group_name}
StandardOutput=journal
StandardError=journal
"""


def generate_systemd_timer(group, group_name):
    """Generate systemd timer file content.

    Args:
            group: Group configuration dict
            group_name: Name of the group

    Returns:
            str: Timer file content

    Raises:
            ValueError: If the group's cron schedule cannot be expressed as OnCalendar
    """
    cron_schedule = get_schedule_string(group)
    on_calendar = cron_to_oncalendar(cron_schedule)

    return f"""[Unit]
Description=Timer for signalbox - {_unit_description(group, group_name)}

[Timer]
# Converted from cron schedule: {cron_schedule}
# Verify with: systemd-analyze calendar '{on_calendar}'
OnCalendar={on_calendar}
# Run a missed start (computer off or asleep) as soon as the timer is active again
Persistent=true

[Install]
WantedBy=timers.target
"""


def export_systemd(group, group_name, user=False):
    """Export systemd service and timer files for a group.

    Args:
            group: Group configuration dict
            group_name: Name of the group
            user: True to generate a user unit instead of a system unit

    Returns:
            ExportResult: Result of the export operation
    """
    # Validate group
    is_valid, error = validate_group_for_export(group, group_name)
    if not is_valid:
        return ExportResult(success=False, error=error)

    # Generate both files before writing anything so a bad schedule leaves no partial export
    try:
        timer_content = generate_systemd_timer(group, group_name)
    except ValueError as e:
        return ExportResult(success=False, error=f"Group '{group_name}' schedule can't be converted for systemd: {e}")
    service_content = generate_systemd_service(group, group_name, user=user)

    # Create export directory
    export_base_dir = resolve_path(get_config_value("paths.systemd_export_dir", "systemd"))
    export_dir = os.path.join(export_base_dir, group_name)
    os.makedirs(export_dir, exist_ok=True)

    service_name = f"signalbox-{group_name}"
    service_file = os.path.join(export_dir, f"{service_name}.service")
    timer_file = os.path.join(export_dir, f"{service_name}.timer")

    with open(service_file, "w") as f:
        f.write(service_content)

    with open(timer_file, "w") as f:
        f.write(timer_content)

    return ExportResult(success=True, files=[service_file, timer_file])


def get_systemd_install_instructions(service_file, timer_file, group_name, user=False):
    """Get installation instructions for systemd files.

    Returns:
            list: List of instruction strings
    """
    service_name = f"signalbox-{group_name}"
    instructions = []

    if user:
        install_path = "~/.config/systemd/user/"
        instructions.extend(
            [
                "To install (user mode):",
                f"  mkdir -p {install_path}",
                f"  cp {service_file} {timer_file} {install_path}",
                "  systemctl --user daemon-reload",
                f"  systemctl --user enable {service_name}.timer",
                f"  systemctl --user start {service_name}.timer",
                "",
                "To check status:",
                f"  systemctl --user status {service_name}.timer",
            ]
        )
    else:
        instructions.extend(
            [
                "To install (requires root):",
                f"  sudo cp {service_file} {timer_file} /etc/systemd/system/",
                "  sudo systemctl daemon-reload",
                f"  sudo systemctl enable {service_name}.timer",
                f"  sudo systemctl start {service_name}.timer",
                "",
                "To check status:",
                f"  sudo systemctl status {service_name}.timer",
            ]
        )

    return instructions


def generate_cron_entry(group, group_name):
    """Generate cron entry for a group.

    Args:
            group: Group configuration dict
            group_name: Name of the group

    Returns:
            str: Cron entry line
    """
    task_dir = get_task_dir()
    signalbox_cmd = get_signalbox_command()

    home = shlex.quote(task_dir)
    return f"{get_schedule_string(group)} cd {home} && SIGNALBOX_HOME={home} {signalbox_cmd} group run {group_name}"


def export_cron(group, group_name):
    """Export crontab entry for a group.

    Args:
            group: Group configuration dict
            group_name: Name of the group

    Returns:
            ExportResult: Result of the export operation with cron_entry attribute
    """
    # Validate group
    is_valid, error = validate_group_for_export(group, group_name)
    if not is_valid:
        return ExportResult(success=False, error=error)

    # Create export directory
    export_base_dir = resolve_path(get_config_value("paths.cron_export_dir", "cron"))
    export_dir = os.path.join(export_base_dir, group_name)
    os.makedirs(export_dir, exist_ok=True)

    cron_file = os.path.join(export_dir, f"{group_name}.cron")
    cron_entry = generate_cron_entry(group, group_name)

    # Write to file
    with open(cron_file, "w") as f:
        f.write(f"# {_unit_description(group, group_name)}\n")
        f.write(f"{cron_entry}\n")

    result = ExportResult(success=True, files=[cron_file])
    result.cron_entry = cron_entry

    return result


# Each crontab change first saves the old crontab here (in the signalbox home); the newest ones are kept
CRONTAB_BACKUP_DIR = "backups"
CRONTAB_BACKUPS_KEPT = 20


def read_crontab():
    """The current crontab as a list of lines ([] if the user has none).

    Raises:
        SignalboxError: if the crontab cannot be read. Never write a crontab built from a
            listing that failed: it would delete the user's other jobs.
    """
    try:
        listed = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    except FileNotFoundError:
        # Arch, Fedora and others ship no cron by default
        raise SignalboxError(
            "cron is not installed (no 'crontab' command). Install cronie, or use a systemd timer:"
            " signalbox export-systemd <group> --user"
        )
    if listed.returncode == 0:
        return listed.stdout.splitlines()
    if "no crontab" in listed.stderr.lower():
        return []
    raise SignalboxError(f"Cannot read your crontab: {listed.stderr.strip()}")


def backup_crontab(lines):
    """Save lines to backups/crontab-<timestamp>.txt (0o600) and keep only the newest backups. Returns the path."""
    directory = resolve_path(CRONTAB_BACKUP_DIR)
    os.makedirs(directory, exist_ok=True)
    os.chmod(directory, 0o700)  # a crontab can hold paths and tokens
    path = os.path.join(directory, f"crontab-{format_timestamp(datetime.now())}.txt")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("".join(line + "\n" for line in lines))
    backups = sorted(f for f in os.listdir(directory) if f.startswith("crontab-") and f.endswith(".txt"))
    for old in backups[:-CRONTAB_BACKUPS_KEPT]:
        os.remove(os.path.join(directory, old))
    return path


def change_crontab(is_replaced, new_lines):
    """Remove the lines for which is_replaced(line) is true and put new_lines where the first of them was.

    Saves the old crontab with backup_crontab() before it writes. When the result is the
    same as now, it writes nothing and makes no backup.

    Returns:
        tuple: (number of lines removed, backup path or None if nothing changed)

    Raises:
        SignalboxError: if the crontab cannot be read or written (it is left unchanged)
    """
    lines = read_crontab()
    result, placed = [], False
    for line in lines:
        if is_replaced(line):
            if not placed:
                result.extend(new_lines)
                placed = True
            continue
        result.append(line)
    if not placed:
        result.extend(new_lines)
    if result == lines:
        return 0, None
    backup = backup_crontab(lines)
    written = subprocess.run(
        ["crontab", "-"], input="".join(line + "\n" for line in result), capture_output=True, text=True
    )
    if written.returncode != 0:
        raise SignalboxError(f"Cannot write your crontab: {written.stderr.strip()} (the old one is in {backup})")
    return len(lines) - (len(result) - len(new_lines)), backup


def _ours(line):
    """True for a crontab line that signalbox wrote for this signalbox home."""
    return f"SIGNALBOX_HOME={shlex.quote(get_task_dir())} " in line


def is_group_line(line, group_name=None):
    """A line that runs group_name (or any group, if None) for this signalbox home."""
    tail = line.rstrip()
    if not _ours(line):
        return False
    return tail.endswith(f" group run {group_name}") if group_name else " group run " in tail


def is_catch_up_line(line):
    return _ours(line) and line.rstrip().endswith(" run-overdue")


def catch_up_minutes():
    """scheduling.catch_up_minutes: how often cron runs `signalbox run-overdue` (0 = no catch-up).

    Fallback matches the value in the shipped signalbox.yaml.
    """
    return get_config_value("scheduling.catch_up_minutes", 0)


def catch_up_entry(minutes):
    home = shlex.quote(get_task_dir())
    return f"*/{minutes} * * * * cd {home} && SIGNALBOX_HOME={home} {get_signalbox_command()} run-overdue"


def install_cron_entries(entries, group_names=None):
    """Put the group entries in the crontab and add or remove the catch-up line to match the setting.

    group_names: the groups whose old lines are replaced; None replaces every signalbox
    group line of this home (so groups that lost their schedule lose their line too).

    Returns:
        tuple: (number of old lines removed, backup path or None if nothing changed)
    """
    minutes = catch_up_minutes()
    new_lines = list(entries) + ([catch_up_entry(minutes)] if minutes else [])

    def replaced(line):
        if is_catch_up_line(line):
            return True
        return is_group_line(line) if group_names is None else any(is_group_line(line, n) for n in group_names)

    return change_crontab(replaced, new_lines)


def get_cron_install_instructions(cron_file, cron_entry, group):
    """Get installation instructions for cron entry.

    Returns:
            list: List of instruction strings
    """
    name = group.get("name", "GROUP")
    return [
        "Crontab entry:",
        f"# {_unit_description(group, '')}",
        cron_entry,
        "",
        "To install it (signalbox saves a backup of your crontab first):",
        f"  signalbox export-cron {name} --install",
        "Or add the line above yourself with: crontab -e",
    ]
