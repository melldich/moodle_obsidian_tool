from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from moodle2obsidian import mcp_server as srv
from moodle2obsidian.config import Settings
from moodle2obsidian.errors import M2OError
from moodle2obsidian.state import State
from moodle2obsidian.vault.writer import VaultWriter
from test_vault import populated  # noqa: F401  (fixture)


@pytest.fixture
def vault(populated: tuple[State, Settings], monkeypatch: pytest.MonkeyPatch) -> Settings:  # noqa: F811
    state, settings = populated
    VaultWriter(state, settings).write_all()
    db = Path(state.conn.execute("PRAGMA database_list").fetchone()["file"])
    state.close()
    monkeypatch.setattr(srv, "state_path", lambda: db)
    return settings


def test_search_and_read(vault: Settings) -> None:
    hits = srv.search_notes(vault, "trees graphs")
    assert hits and hits[0]["path"].endswith("ALG 01 Week 1_ Graphs.md")
    assert "Trees are graphs" in srv.read_note(vault, hits[0]["path"])
    assert srv.search_notes(vault, "   ") == []


@pytest.mark.parametrize(
    "path", ["../outside.md", "..\\outside.md", "C:/Windows/win.ini", "/etc/passwd", "ALG Алгоритми/x.md", "a\x00.md"]
)
def test_read_is_confined_to_the_vault(vault: Settings, path: str) -> None:
    (vault.vault.path / "outside.md").write_text("secret", encoding="utf-8")
    with pytest.raises(M2OError):
        srv.read_note(vault, path)


def test_courses_and_deadlines(vault: Settings) -> None:
    assert srv.list_courses(vault)[0]["title"] == "ALG Алгоритми"
    assert srv.upcoming_deadlines(vault, 30) == []  # the fixture's deadlines are in 2100


def test_tools_are_read_only_unless_sync_allowed(vault: Settings) -> None:
    tools = asyncio.run(srv.build_server(vault).list_tools())
    assert {t.name for t in tools} == {"search", "read", "courses", "deadlines"}
    assert all(t.annotations and t.annotations.read_only_hint for t in tools)
    with_sync = asyncio.run(srv.build_server(vault, allow_sync=True).list_tools())
    assert "run_sync" in {t.name for t in with_sync}
