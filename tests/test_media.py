from __future__ import annotations

import json
from pathlib import Path

import pytest

from moodle2obsidian.config import Settings, TranscriptionConfig
from moodle2obsidian.media import transcribe as tr
from moodle2obsidian.media.transcribe import (
    AudioUnavailable,
    Segment,
    VideoError,
    choose_track,
    parse_json3,
    parse_vtt,
    to_markdown,
    to_srt,
    transcribe_pending,
)
from moodle2obsidian.media.videos import Video, topic_videos, video_from_url
from moodle2obsidian.notes.summarize import topic_jobs
from moodle2obsidian.state import State

YT = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


@pytest.mark.parametrize(
    "url",
    [
        YT + "&t=10s",
        "https://youtu.be/dQw4w9WgXcQ?si=abc",
        "https://www.youtube.com/embed/dQw4w9WgXcQ",
        "https://www.youtube.com/watch?feature=share&amp;v=dQw4w9WgXcQ",
    ],
)
def test_youtube_links_share_one_key(url: str) -> None:
    video = video_from_url(url, "Lecture")
    assert video is not None and video.key == "yt-dQw4w9WgXcQ" and video.url == YT  # gitleaks:allow (YouTube video id)


def test_non_video_links_are_ignored() -> None:
    assert video_from_url("https://www.youtube.com/@CoreySchafer", "channel") is None
    assert video_from_url("https://example.com/watch?v=dQw4w9WgXcQ", "other site") is None
    drive = video_from_url("https://drive.google.com/file/d/1AbCdEfGhIjK/view?usp=sharing", "rec")
    assert drive is not None and drive.key == "gd-1AbCdEfGhIjK"  # gitleaks:allow (Drive file id)


def test_choose_track_prefers_manual_then_original_language() -> None:
    auto = {"en": [], "uk": [], "uk-orig": [], "ru": []}
    assert choose_track({"language": "uk", "subtitles": {"en": []}, "automatic_captions": auto}) == "en"
    assert choose_track({"language": "uk", "subtitles": {"live_chat": []}, "automatic_captions": auto}) == "uk-orig"
    assert choose_track({"automatic_captions": {"fr": [], "en-orig": []}}) == "en-orig"
    assert choose_track({"language": "uk", "automatic_captions": {}}) is None


def test_parsers_and_outputs() -> None:
    data = {
        "events": [
            {"tStartMs": 0, "dDurationMs": 2000, "segs": [{"utf8": "Привіт"}, {"utf8": " світ"}]},
            {"tStartMs": 2000, "aAppend": 1, "segs": [{"utf8": "\n"}]},
            {"tStartMs": 61000, "dDurationMs": 1500, "segs": [{"utf8": "далі"}]},
        ]
    }
    segments = parse_json3(data)
    assert [s.text for s in segments] == ["Привіт світ", "далі"]
    assert to_markdown(segments) == "[00:00] Привіт світ\n\n[01:01] далі\n"
    assert "00:01:01,000 --> 00:01:02,500" in to_srt(segments)
    vtt = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<c>hello</c>\n\n00:00:02.000 --> 00:00:03.000\nhello\n"
    assert [(s.start, s.text) for s in parse_vtt(vtt)] == [(1.0, "hello")]  # rolling duplicate dropped


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[State, Settings]:
    data = tmp_path / "data"
    monkeypatch.setattr("moodle2obsidian.config.data_dir", lambda: data)
    monkeypatch.setattr(tr, "data_dir", lambda: data)
    state = State(data / "state.db")
    sections = [
        {"id": 1, "section": 1, "name": "Week 1", "summary": f'<iframe src="{YT}"></iframe>', "modules": [11]},
        {"id": 2, "section": 2, "name": "Week 2", "summary": "", "modules": [12, 13]},
    ]
    state.upsert_course({"id": 7, "shortname": "CS", "fullname": "CS", "sections": sections})
    urls = {11: "https://youtu.be/aaaaaaaaaaa", 12: "https://youtu.be/bbbbbbbbbbb", 13: YT}
    for cmid, url in urls.items():
        contents = [{"type": "url", "fileurl": url}]
        module = {"id": cmid, "modname": "url", "name": f"Lecture {cmid}", "contents": contents}
        state.upsert_module(7, 0, "x", module)
    state.commit()
    settings = Settings.model_validate({"moodle": {"url": "https://moodle.test"}, "vault": {"path": str(tmp_path)}})
    return state, settings


def test_topic_videos_dedupes(env: tuple[State, Settings]) -> None:
    state, _ = env
    course = state.courses()[0]
    modules = state.modules(7)
    week1 = course["sections"][0]
    keys = [v.key for v in topic_videos(state, week1, [modules[11]])]
    assert keys == ["yt-dQw4w9WgXcQ", "yt-aaaaaaaaaaa"]


Env = tuple[State, Settings]


def test_pipeline_caches_budgets_and_feeds_summaries(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    state, settings = env
    calls: list[str] = []

    def fake(video: Video, cfg: TranscriptionConfig, tmp: Path, audio: object) -> tuple[list[Segment], str]:
        calls.append(video.key)
        if video.key == "yt-bbbbbbbbbbb":
            raise VideoError("private video")
        return [Segment(0, 1, f"words of {video.key}")], "captions:uk-orig"

    monkeypatch.setattr(tr, "_transcribe_one", fake)
    settings.transcription.max_videos_per_run = 2
    first = transcribe_pending(state, settings)
    assert first.done + len(first.failed) == 2 and first.pending_left == 1
    transcribe_pending(state, settings)
    assert {"yt-dQw4w9WgXcQ", "yt-aaaaaaaaaaa", "yt-bbbbbbbbbbb"} <= set(calls)

    # a failing video is retried until MAX_ATTEMPTS, then left alone; done videos are never redone
    for _ in range(5):
        report = transcribe_pending(state, settings)
    assert calls.count("yt-bbbbbbbbbbb") == tr.MAX_ATTEMPTS
    assert calls.count("yt-aaaaaaaaaaa") == 1 and report.pending_left == 0
    row = state.get_stage("video:yt-bbbbbbbbbbb", tr.STAGE)
    assert row is not None and json.loads(row["info"])["attempts"] == tr.MAX_ATTEMPTS

    sources = {job.topic: job.sources for job in topic_jobs(state, settings)}
    week1 = [text for _, kind, text in sources["Week 1"] if kind == "video transcript"]
    assert week1 == ["[00:00] words of yt-dQw4w9WgXcQ\n", "[00:00] words of yt-aaaaaaaaaaa\n"]


def test_missing_audio_setup_leaves_videos_pending(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    state, settings = env

    def fake(video: Video, cfg: TranscriptionConfig, tmp: Path, audio: object) -> tuple[list[Segment], str]:
        raise AudioUnavailable("нет ключа", "no key")

    monkeypatch.setattr(tr, "_transcribe_one", fake)
    report = transcribe_pending(state, settings)
    assert report.audio_blocked == "no key" and report.done == 0 and not report.failed
    assert report.pending_left == 3
    assert state.get_stage("video:yt-dQw4w9WgXcQ", tr.STAGE) is None


def test_untrusted_urls_never_reach_yt_dlp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []
    monkeypatch.setattr(tr, "_run", lambda command, timeout, cwd: ran.append(command))
    with pytest.raises(Exception, match=r"private|local|Blocked|resolve"):
        tr._info("http://127.0.0.1/admin", tmp_path, 5)
    assert ran == []


def test_ytdlp_command_has_no_shell_and_separates_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tr, "check_public_url", lambda url: None)
    seen: list[list[str]] = []

    class Proc:
        stdout = b'{"title": "x"}'

    def run(command: list[str], timeout: float, cwd: Path) -> Proc:
        seen.append(command)
        return Proc()

    monkeypatch.setattr(tr, "_run", run)
    tr._info("https://www.youtube.com/watch?v=-dashstart1", tmp_path, 5)
    command = seen[0]
    assert command[-2:] == ["--", "https://www.youtube.com/watch?v=-dashstart1"]
    assert "--ignore-config" in command
