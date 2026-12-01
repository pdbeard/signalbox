"""Run the commands of `root: true` tasks as root, with one sudo prompt per signalbox run.

The first root command starts one helper process through sudo, which asks for the
password (or fingerprint) once, on the terminal. The helper runs each command it is
sent as root, with the same timeout and stop rules as any task (executor.run_command),
and sends the result back. This process still writes the logs, alerts and runtime
state as the user, so no root-owned file ends up in the signalbox home. The helper
exits when this process closes its input.

Protocol: one JSON object per line in each direction.
"""

import atexit
import json
import os
import subprocess
import sys
import threading

import click

from .exceptions import SignalboxError

# Tests run the helper without sudo
SUDO = ["sudo", "--"]
_lock = threading.Lock()
_helper = None
_refused = False  # sudo said no once: never ask again in this run (failed attempts count towards a lockout)

NO_TERMINAL = (
    "sudo can ask for your password only in a terminal."
    " cron and systemd do not run such tasks: when one is due, the tray shows it as waiting."
    " Run it from a terminal with: signalbox run-root"
)


def has_terminal():
    """True if this process has a terminal that sudo can ask on (cron and systemd jobs have none)."""
    try:
        open("/dev/tty").close()
        return True
    except OSError:
        return False


def start():
    """Start the root helper now, so sudo asks before anything runs. Does nothing if it already runs.

    Raises:
        SignalboxError: if there is no terminal, or sudo refused
    """
    global _helper, _refused
    with _lock:
        if _helper is not None and _helper.poll() is None:
            return
        if _refused:
            raise SignalboxError("sudo refused earlier in this run")
        if not has_terminal():
            raise SignalboxError(f"Cannot run a root: true task here: {NO_TERMINAL}")
        click.echo("Root tasks: sudo asks once for this whole run.")
        # -I: ignore PYTHONPATH, the user site and the current directory; -B: no root-owned .pyc files
        helper = subprocess.Popen(
            SUDO + [sys.executable, "-I", "-B", "-m", "signalbox.root_runner"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        if json.loads(helper.stdout.readline() or "{}").get("ready") is not True:
            helper.wait()
            _refused = True
            raise SignalboxError("sudo did not give root (cancelled, or the password was wrong)")
        _helper = helper
        atexit.register(_stop, helper)


def _stop(helper):
    helper.stdin.close()  # the helper exits at the end of its input
    try:
        helper.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def run(command, timeout=None, cwd=None, env=None, grace=None):
    """executor.run_command, but as root: the same result, and the same TimeoutExpired.

    env holds only the task's own variables; the helper adds them to root's environment
    (the one sudo gives it), so a root command never gets the user's HOME or PATH.
    """
    from .executor import stop_grace_seconds

    start()
    request = {
        "command": command,
        "timeout": timeout,
        "cwd": cwd,
        "env": env or {},
        "grace": stop_grace_seconds() if grace is None else grace,
    }
    # shortcut: one helper runs one command at a time, so root tasks of a parallel group run one by one
    with _lock:
        _helper.stdin.write(json.dumps(request) + "\n")
        _helper.stdin.flush()
        line = _helper.stdout.readline()
    if not line:
        raise SignalboxError("The root helper stopped unexpectedly")
    reply = json.loads(line)
    if "error" in reply:
        raise SignalboxError(reply["error"])
    if reply.get("timed_out"):
        timed_out = subprocess.TimeoutExpired(command, timeout, output=reply["stdout"], stderr=reply["stderr"])
        timed_out.returncode = reply["returncode"]
        raise timed_out
    return subprocess.CompletedProcess(command, reply["returncode"], reply["stdout"], reply["stderr"])


def _serve(requests, replies):
    """The helper's loop: run each request with run_command and write its result."""
    from .executor import run_command

    replies.write(json.dumps({"ready": True}) + "\n")
    replies.flush()
    for line in requests:
        request = json.loads(line)
        env = dict(os.environ)
        env.update(request["env"])
        try:
            result = run_command(
                request["command"], timeout=request["timeout"], cwd=request["cwd"], env=env, grace=request["grace"]
            )
            reply = {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
        except subprocess.TimeoutExpired as e:
            reply = {
                "timed_out": True,
                "returncode": getattr(e, "returncode", None),
                "stdout": e.output or "",
                "stderr": e.stderr or "",
            }
        except OSError as e:  # e.g. the working directory is gone
            reply = {"error": f"Cannot run the command as root: {e}"}
        replies.write(json.dumps(reply) + "\n")
        replies.flush()


def main():
    replies = sys.stdout
    sys.stdout = sys.stderr  # only replies may go to the channel back to signalbox
    try:
        _serve(sys.stdin, replies)
    except KeyboardInterrupt:
        pass  # Ctrl+C: run_command already stopped the running command


if __name__ == "__main__":
    main()
