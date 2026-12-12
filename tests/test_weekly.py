from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest
import respx

from moodle2obsidian import notify
from moodle2obsidian import schedule as sch
from moodle2obsidian.config import Settings
from moodle2obsidian.errors import M2OError
from moodle2obsidian.log import redact
from moodle2obsidian.state import State
from moodle2obsidian.vault.writer import VaultWriter
from test_vault import populated  # noqa: F401  (fixture)

TOKEN = "123456:FAKE-test-token"  # pragma: allowlist secret


def test_dashboard_lists_new_this_week(populated: tuple[State, Settings]) -> None:  # noqa: F811
    state, settings = populated
    old = state.conn.execute("UPDATE modules SET updated_at = 0 WHERE cmid != 17")
    assert old.rowcount > 0
    state.commit()
    report = VaultWriter(state, settings).write_all()
    dashboard = (settings.vault.path / "Moodle" / "00 Dashboard.md").read_text(encoding="utf-8")
    section = dashboard.split("## Нове за тиждень", 1)[1].split("##", 1)[0]
    assert "[[ALG 01 Week 1_ Graphs]] — Graph book" in section and "General" not in section
    assert report.new_this_week == ["ALG · ALG 01 Week 1_ Graphs: Graph book"]


def test_report_text_is_plain_and_bounded() -> None:
    text = notify.report_text(["Files: 2"], [f"T{i}" for i in range(20)], ["01.01 — HW1 (ALG)"], "en")
    assert "New this week" in text and "… +5" in text and "HW1" in text


@respx.mock
def test_telegram_send_and_token_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("M2O_TELEGRAM_API_KEY", TOKEN)
    route = respx.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    notify.send("42", "x" * 5000)
    sent = route.calls.last.request
    assert b'"chat_id":"42"' in sent.content.replace(b" ", b"") and len(sent.content) < 4200
    assert "parse_mode" not in sent.content.decode()
    assert TOKEN not in redact(f"GET https://api.telegram.org/bot{TOKEN}/getUpdates")


@respx.mock
def test_detect_chat_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("M2O_TELEGRAM_API_KEY", TOKEN)
    updates = {"ok": True, "result": [{"message": {"chat": {"id": 1}}}, {"message": {"chat": {"id": 777}}}]}
    respx.post(f"https://api.telegram.org/bot{TOKEN}/getUpdates").mock(return_value=httpx.Response(200, json=updates))
    assert notify.detect_chat_id() == "777"


def test_missing_token_is_clear() -> None:
    with pytest.raises(M2OError, match="set-key telegram"):
        notify.send("1", "hi")


def test_windows_task_uses_argv_without_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(sch.sys, "platform", "win32")
    monkeypatch.setattr(sch, "_run", lambda cmd: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    sch.install("tue", "07:30")
    cmd = seen[0]
    assert cmd[:2] == ["schtasks", "/Create"] and cmd[cmd.index("/D") + 1] == "TUE"
    assert cmd[cmd.index("/ST") + 1] == "07:30" and "moodle2obsidian sync" in cmd[-1]


@pytest.mark.parametrize(("day", "at"), [("XYZ", "09:00"), ("MON", "25:00"), ("MON", "9am")])
def test_bad_schedule_rejected(day: str, at: str) -> None:
    with pytest.raises(M2OError):
        sch.install(day, at)


def test_unit_files(tmp_path: Path) -> None:
    service, timer = sch.systemd_units("FRI", 18, 5)
    assert "OnCalendar=Fri *-*-* 18:05:00" in timer and "moodle2obsidian" in service
    plist = sch.launchd_plist("SUN", 8, 0)
    assert "<key>Weekday</key><integer>0</integer>" in plist
