"""Weekly `sync` via the OS scheduler: Task Scheduler (Windows), launchd (macOS), a systemd user timer (Linux)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from .errors import M2OError

NAME = "moodle2obsidian-sync"
DAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")


def sync_command() -> list[str]:
    return [sys.executable, "-m", "moodle2obsidian", "sync"]


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    # fixed argv, no shell; the only variable parts are our own interpreter path and validated day/time
    return subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)  # noqa: S603


def _check(proc: subprocess.CompletedProcess[str]) -> str:
    if proc.returncode != 0:
        reason = (proc.stderr or proc.stdout).strip()[-300:]
        raise M2OError(f"Планировщик: {reason}", f"Scheduler: {reason}")
    return proc.stdout.strip()


def _parse(day: str, at: str) -> tuple[str, int, int]:
    day = day.upper()[:3]
    try:
        hour, minute = (int(x) for x in at.split(":"))
    except ValueError:
        hour = minute = -1
    if day not in DAYS or not (0 <= hour < 24 and 0 <= minute < 60):
        raise M2OError("Нужно: --day MON..SUN --time HH:MM", "Expected: --day MON..SUN --time HH:MM")
    return day, hour, minute


def _launchd_plist() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"io.github.{NAME}.plist"


def _systemd_dir() -> Path:
    return Path.home() / ".config" / "systemd" / "user"


def launchd_plist(day: str, hour: int, minute: int) -> str:
    args = "".join(f"<string>{a}</string>" for a in sync_command())
    weekday = (DAYS.index(day) + 1) % 7  # launchd: 0 = Sunday
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        f'<plist version="1.0"><dict><key>Label</key><string>io.github.{NAME}</string>'
        f"<key>ProgramArguments</key><array>{args}</array>"
        f"<key>StartCalendarInterval</key><dict><key>Weekday</key><integer>{weekday}</integer>"
        f"<key>Hour</key><integer>{hour}</integer><key>Minute</key><integer>{minute}</integer></dict>"
        "</dict></plist>\n"
    )


def systemd_units(day: str, hour: int, minute: int) -> tuple[str, str]:
    exec_line = " ".join(f'"{a}"' for a in sync_command())
    service = f"[Unit]\nDescription=moodle2obsidian weekly sync\n\n[Service]\nType=oneshot\nExecStart={exec_line}\n"
    timer = (
        "[Unit]\nDescription=moodle2obsidian weekly sync\n\n"
        f"[Timer]\nOnCalendar={day.title()} *-*-* {hour:02}:{minute:02}:00\nPersistent=true\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    return service, timer


def install(day: str = "MON", at: str = "09:00") -> str:
    day, hour, minute = _parse(day, at)
    if sys.platform == "win32":
        task = subprocess.list2cmdline(sync_command())
        # /RL LIMITED: no elevation; runs only while the user is logged on (no stored password)
        _check(
            _run(
                ["schtasks", "/Create", "/F", "/TN", NAME, "/SC", "WEEKLY", "/D", day,
                 "/ST", f"{hour:02}:{minute:02}", "/RL", "LIMITED", "/TR", task]
            )
        )  # fmt: skip
        return f"Task Scheduler: {NAME}"
    if sys.platform == "darwin":
        plist = _launchd_plist()
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text(launchd_plist(day, hour, minute), encoding="utf-8")
        _run(["launchctl", "unload", str(plist)])
        _check(_run(["launchctl", "load", str(plist)]))
        return str(plist)
    if not shutil.which("systemctl"):
        raise M2OError(
            "Нет systemd — добавьте в crontab: " + " ".join(sync_command()),
            "No systemd — add to crontab: " + " ".join(sync_command()),
        )
    service, timer = systemd_units(day, hour, minute)
    units = _systemd_dir()
    units.mkdir(parents=True, exist_ok=True)
    (units / f"{NAME}.service").write_text(service, encoding="utf-8")
    (units / f"{NAME}.timer").write_text(timer, encoding="utf-8")
    _check(_run(["systemctl", "--user", "daemon-reload"]))
    _check(_run(["systemctl", "--user", "enable", "--now", f"{NAME}.timer"]))
    return str(units / f"{NAME}.timer")


def status() -> str | None:
    """A short description of the installed schedule, or None."""
    if sys.platform == "win32":
        proc = _run(["schtasks", "/Query", "/TN", NAME, "/FO", "LIST"])
        return proc.stdout.strip() if proc.returncode == 0 else None
    if sys.platform == "darwin":
        return str(_launchd_plist()) if _launchd_plist().is_file() else None
    proc = _run(["systemctl", "--user", "list-timers", f"{NAME}.timer", "--no-pager"])
    return proc.stdout.strip() if proc.returncode == 0 and NAME in proc.stdout else None


def remove() -> bool:
    if sys.platform == "win32":
        return _run(["schtasks", "/Delete", "/F", "/TN", NAME]).returncode == 0
    if sys.platform == "darwin":
        plist = _launchd_plist()
        if not plist.is_file():
            return False
        _run(["launchctl", "unload", str(plist)])
        plist.unlink()
        return True
    units = _systemd_dir()
    if not (units / f"{NAME}.timer").is_file():
        return False
    _run(["systemctl", "--user", "disable", "--now", f"{NAME}.timer"])
    for suffix in ("timer", "service"):
        (units / f"{NAME}.{suffix}").unlink(missing_ok=True)
    _run(["systemctl", "--user", "daemon-reload"])
    return True
