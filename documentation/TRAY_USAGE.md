# Signalbox System Tray - Usage Guide

## Overview
The signalbox tray icon shows the status of your scheduled groups and your tasks. The tray does not run tasks. cron or systemd run them (see `signalbox export-cron` and `signalbox export-systemd`), and the tray shows the result of each run.

The color of the icon shows the results:
- **Red**: a task or a group failed, the latest run of a task raised a `critical` alert, or a task or group file does not load (for example, a YAML syntax error). The tooltip names the file.

- **Yellow**: nothing failed, but a scheduled group is overdue, the latest run of a task raised a `warning` alert, or a task skipped too many runs in a row. The menu and the tooltip show which tasks have warnings. A group is overdue when its last due time went by, and it did not run. Possible causes: the cron or systemd job is not installed, the export is out of date, or the computer was asleep. For a computer that sleeps, set `scheduling.catch_up_minutes`: then signalbox runs the missed groups soon after the computer wakes (refer to [SCHEDULING_EXAMPLES.md](SCHEDULING_EXAMPLES.md#catch-up-after-sleep)). A task warns after `execution.skip_warn_after` skipped runs in a row (3 by default).
- **Green**: all tasks and groups were successful, and there is nothing new to look at.

The menu also shows when each scheduled group runs next. To turn the icon green after you looked at the failures and warnings, use **Mark all as seen**.

A task or group that never ran shows in the menu as "never run". It does not change the color of the icon.

A task that signalbox skipped on purpose (its `run_if` check failed, or its last run was still running) shows as "skipped" with the reason. One skip does not change the color of the icon. A task for a different platform (`platforms`) does not show.

When a group becomes overdue, the tray also sends a desktop notification (once, unless `group_notifications.enabled` is false). On a machine without a tray, `signalbox status` shows the same information.

A group is overdue when its `schedule` was due more than 5 minutes ago (plus the time its last run took), and its last run is older than that due time.

## Installation
The tray app must have PyQt6. PyQt6 is an optional extra. To install signalbox with the tray app, use one of these commands:
```bash
pipx install ".[tray]"
# or, in a development environment
pip install -e ".[tray]"
```

## Running the Tray App
Run this command:
```bash
signalbox-tray
```

The tray icon shows in your system tray or taskbar. To start it each time you log in, see [Autostart](#autostart).

### Verbose Mode (Troubleshooting)
To print each status update and each error to the console, use `--verbose` (or `-v`):
```bash
signalbox-tray --verbose
```

## Configuration
Set the tray settings in `signalbox.yaml`:

```yaml
tray:
  enabled: true           # Enable/disable the tray icon
  poll_interval: 30       # How often to check status (seconds)
  terminal: ""            # The terminal that the tray opens (see below)
```

`terminal` is the command that opens a terminal. `{command}` shows where the command to run goes. Without `{command}`, the command goes at the end. For example: `"foot {command}"`, `"alacritty -e {command}"`, `"wezterm start -- {command}"`, `"gnome-terminal -- {command}"`. When it is empty, the tray uses `$TERMINAL`, then `xdg-terminal-exec`, then the first terminal it finds (foot, kitty, ghostty, alacritty, wezterm, konsole, gnome-terminal, xterm). On macOS it uses Terminal.app. If the tray finds no terminal, it copies the command to the clipboard and tells you.

On a server or a system without a display, set `enabled: false`.

The tray reads the configuration and the run status again at each poll. The tray reads `enabled` and `poll_interval` only when it starts. After you change them, start the tray again.

## Tray Menu Options
Click the tray icon to open the menu. Each row starts with a coloured circle: 🔴 failed or a critical alert, 🟡 overdue, waiting or a warning, 🟢 OK, ⚪ never run or skipped. The colours are text, not icons, so they show the same in every panel. The coloured rows only show status: clicking one does nothing. Every item that does something says so: ▶ runs a group in a terminal, 📄 opens a log. The menu has these items:
- **Summary**: the first line tells you the result, for example "All OK" or "1 failed, 2 warnings".
- **Needs attention**: each item that makes the icon red or yellow, with the reason. For an alert, the reason is the `message` of the alert. Signalbox shows this section only when there is something to look at. Under each item is what you can do about it: **📄 Open TASK log** opens the latest log of a task. **▶ Run GROUP now in a terminal…** runs an overdue group (`signalbox run-overdue GROUP`). **▶ Run GROUP in a terminal (sudo)…** runs a group that is waiting for root (`signalbox run-root GROUP`), where sudo asks for your password. When more than one group is waiting, **▶ Run all N waiting groups in a terminal (sudo)…** runs them all with one sudo prompt.
- **Groups**: each group, with the time of its last run and the time of its next run, or "overdue" with the time it was due. The color of a group also shows the worst result of its tasks. Open a group to see the status of its tasks.
- **Other tasks**: the tasks that are not in a group.
- **Mark all as seen**: the icon ignores failures and alerts from runs before now. A later run that fails or raises an alert changes the icon again. Overdue groups still show. You can click this item only when there is something to mark. After you click it, the item changes to **Mark all as unseen**, which undoes it.
- **Notifications**: turns on or off the desktop notifications that signalbox sends (alerts and group summaries). This replaces `alerts.notifications.enabled` and `group_notifications.enabled` for the CLI too. The tray stores this switch in `runtime/tray_state.json`, not in `signalbox.yaml`. To use the values from `signalbox.yaml` again, delete their keys from `runtime/tray_state.json`.
- **Open logs folder**: opens the folder with the logs of all tasks.
- **Open config folder**: opens the `config/` folder of your signalbox home.
- **Quit**: closes the tray app.

The tray never runs tasks itself: it only opens a terminal, in which you see the output and can stop the run with Ctrl+C. To run any other task or group by hand, use the CLI: `signalbox run NAME` or `signalbox group run NAME`.

## Platform Support
- **macOS**: full support
- **Linux (X11)**: full support
- **Linux (Wayland)**: the support depends on the compositor. The tray works on KDE Plasma, and on Sway with tray support.
- **Hyprland**: possibly, waybar is necessary for tray support.
- **GNOME**: limited support. Possibly, a tray extension is necessary.

## Autostart
To start the tray when you log in, do the steps for your system.

### Linux
Make the file `~/.config/autostart/signalbox-tray.desktop`:
```desktop
[Desktop Entry]
Type=Application
Name=Signalbox Tray
Exec=/home/USERNAME/.local/bin/signalbox-tray
Hidden=false
NoDisplay=false
X-GNOME-Autostart-enabled=true
```

### Compositor-specific (Hyprland, sway)
Add this line to the configuration of your compositor:
```
exec-once = signalbox-tray
```

### macOS

**Option 1: Login Items (GUI)**
1. Open **System Settings** > **General** > **Login Items**.
2. Click the **+** button. Add the full path to the signalbox-tray executable, for example `/Users/USERNAME/.local/bin/signalbox-tray`. If pipx put it in a different location, use that location.
3. The tray starts automatically when you log in.

**Option 2: launchd (advanced)**
1. Make a file at `~/Library/LaunchAgents/com.signalbox.tray.plist` with these contents:
```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.signalbox.tray</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/USERNAME/.local/bin/signalbox-tray</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
</dict>
</plist>
```
2. Load the file with this command:
```sh
launchctl load ~/Library/LaunchAgents/com.signalbox.tray.plist
```
3. The tray starts automatically when you log in.

**Note:** change the path to signalbox-tray if necessary. To find the path, use `which signalbox-tray`.

## Customization
### Custom Icons
The tray shows the signalbox box with one tile in the colour of the status. The icons are in the `signalbox/icons/` directory of the package:
- `green.png`: all OK
- `yellow.png`: a scheduled group is overdue, or a task has a warning
- `red.png`: a task or a group failed

They are made from the SVG files in `logo/` (`tray-icon-ok.svg`, `tray-icon-overdue.svg`, `tray-icon-failed.svg`). To change them, edit the SVG files and run `python3 generate_icons.py` from the repository root (it needs `rsvg-convert`, from librsvg). You can also replace the PNG files directly: use square PNG files of 128x128 pixels with a transparent background.

## Troubleshooting
- **The icon does not show**: make sure that your compositor has tray support. This is frequently the cause on Wayland.
- **Permission errors**: make sure that you can read and write the signalbox configuration and logs.
- **The tray stops immediately**: make sure that `tray.enabled` is `true` in the configuration.
- **The status does not change**: hold the pointer on the icon. If the tray cannot read the status, the tooltip shows the error. You can also run the tray with `--verbose`.
- **A group shows as overdue, but you did not schedule it**: the group has a `schedule` field. Remove the field, or install the job with `signalbox export-cron` or `signalbox export-systemd`.

## Possible Future Changes
- Show the status of remote signalbox instances
