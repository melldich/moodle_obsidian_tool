"""Transcribe topic videos: YouTube/Drive captions first (free, no download), audio + Whisper only without them.

Audio goes through yt-dlp → ffmpeg (16 kHz mono Opus, 10-minute chunks) → Groq's free Whisper API or a local
faster-whisper model. Results are cached per video in <data>/transcripts/<key>.{srt,md} and tracked in `stages`.
Every external program runs with a fixed argv (no shell) and a timeout; downloaded media is never executed.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx

from ..config import Settings, TranscriptionConfig, data_dir
from ..errors import M2OError
from ..fsutil import secure_mkdir, secure_write_text
from ..log import redact, register_secret
from ..safety import check_public_url
from ..state.db import State
from .videos import Video, topic_videos

log = logging.getLogger(__name__)
STAGE = "transcribed"
VERSION = 1
MAX_ATTEMPTS = 3  # a video that keeps failing (private, deleted) stops eating the per-run budget
CHUNK_SEC = 600
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
SUB_PREFIXES = ("uk", "en", "ru")


@dataclass
class Segment:
    start: float
    end: float
    text: str


@dataclass
class TranscribeReport:
    done: int = 0
    from_captions: int = 0
    from_audio: int = 0
    cached: int = 0
    pending_left: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    audio_blocked: str | None = None


class VideoError(Exception):
    """This video cannot be transcribed (private, no audio, too long, …)."""


class AudioUnavailable(M2OError):
    """Audio transcription is not set up (no key, no ffmpeg, rate limit); captions still work."""


class AudioBackend(Protocol):
    def transcribe(self, audio: Path) -> list[Segment]: ...


# ---------------------------------------------------------------- outputs


def _stamp(seconds: float, srt: bool = False) -> str:
    ms = round(seconds * 1000)
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}" if srt else (f"{h}:{m:02}:{s:02}" if h else f"{m:02}:{s:02}")


def to_srt(segments: list[Segment]) -> str:
    return "\n".join(
        f"{i}\n{_stamp(s.start, True)} --> {_stamp(s.end, True)}\n{s.text}\n" for i, s in enumerate(segments, 1)
    )


def to_markdown(segments: list[Segment], paragraph_sec: float = 60) -> str:
    """Readable text in ~1-minute paragraphs, each starting with its timestamp."""
    paragraphs: list[str] = []
    start, words = 0.0, []
    for seg in segments:
        if words and seg.start - start >= paragraph_sec:
            paragraphs.append(f"[{_stamp(start)}] " + " ".join(words))
            words = []
        if not words:
            start = seg.start
        words.append(seg.text)
    if words:
        paragraphs.append(f"[{_stamp(start)}] " + " ".join(words))
    return "\n\n".join(paragraphs) + "\n"


def load_transcript(directory: Path, key: str) -> str | None:
    path = directory / f"{key}.md"
    return path.read_text(encoding="utf-8") if path.is_file() else None


# ---------------------------------------------------------------- captions


def parse_json3(data: dict[str, Any]) -> list[Segment]:
    segments = []
    for event in data.get("events") or []:
        text = "".join(str(seg.get("utf8") or "") for seg in event.get("segs") or []).replace("\n", " ").strip()
        if text:
            start = int(event.get("tStartMs") or 0) / 1000
            segments.append(Segment(start, start + int(event.get("dDurationMs") or 0) / 1000, text))
    return segments


def parse_vtt(text: str) -> list[Segment]:
    segments: list[Segment] = []
    for block in text.replace("\r", "").split("\n\n"):
        lines = [line for line in block.split("\n") if line.strip()]
        timing = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if timing is None:
            continue
        start, end = (_seconds(part.split()[0]) for part in lines[timing].split("-->"))
        body = " ".join(lines[timing + 1 :])
        body = " ".join(_strip_tags(body).split())
        if body and (not segments or segments[-1].text != body):  # auto-captions repeat rolling lines
            segments.append(Segment(start, end, body))
    return segments


def _strip_tags(text: str) -> str:
    return re.sub(r"<[^>]*>", "", text)


def _seconds(stamp: str) -> float:
    parts = stamp.replace(",", ".").split(":")
    return sum(float(p) * 60**i for i, p in enumerate(reversed(parts)))


def choose_track(info: dict[str, Any]) -> str | None:
    """Manual subtitles first, then YouTube's speech recognition in the video's own language."""
    manual = [k for k in info.get("subtitles") or {} if k != "live_chat"]
    auto = list(info.get("automatic_captions") or {})
    language = str(info.get("language") or "")
    for prefix in ((language,) if language else ()) + SUB_PREFIXES:
        for key in manual:
            if key == prefix or key.startswith(prefix + "-"):
                return key
    if language and f"{language}-orig" in auto:
        return f"{language}-orig"
    orig = [k for k in auto if k.endswith("-orig")]
    if orig:
        return orig[0]
    return language if language in auto else None


# ---------------------------------------------------------------- external programs


def _run(command: list[str], timeout: float, cwd: Path) -> subprocess.CompletedProcess[bytes]:
    try:
        # fixed argv, no shell; untrusted URLs come after "--"
        proc = subprocess.run(command, capture_output=True, timeout=timeout, check=False, cwd=cwd)  # noqa: S603
    except subprocess.TimeoutExpired:
        raise VideoError(f"timeout after {timeout:.0f}s") from None
    if proc.returncode != 0:
        lines = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        errors = [line for line in lines if "ERROR" in line] or lines
        raise VideoError(redact(errors[-1])[:300] if errors else f"exit code {proc.returncode}")
    return proc


def _ytdlp(*args: str) -> list[str]:
    command = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist", "--no-progress"]
    command += ["--socket-timeout", "30", "--retries", "3"]
    if not shutil.which("deno") and shutil.which("node"):
        command += ["--js-runtimes", "node"]  # YouTube's player challenges need a JS runtime
    return [*command, *args]


def _info(url: str, tmp: Path, timeout: float) -> dict[str, Any]:
    check_public_url(url)
    proc = _run(_ytdlp("--dump-single-json", "--", url), timeout, tmp)
    try:
        info: dict[str, Any] = json.loads(proc.stdout)
    except ValueError:
        raise VideoError("yt-dlp returned no metadata") from None
    (tmp / "info.json").write_bytes(proc.stdout)
    return info


def fetch_captions(info: dict[str, Any], tmp: Path, timeout: float) -> tuple[list[Segment], str] | None:
    track = choose_track(info)
    if track is None:
        return None
    _run(
        _ytdlp(
            "--load-info-json", str(tmp / "info.json"), "--skip-download", "--write-subs", "--write-auto-subs",
            "--sub-langs", track, "--sub-format", "json3/vtt/best", "-o", str(tmp / "subs"),
        ),
        timeout,
        tmp,
    )  # fmt: skip
    for path in tmp.glob("subs.*"):
        raw = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".json3":
            segments = parse_json3(json.loads(raw))
        elif path.suffix == ".vtt":
            segments = parse_vtt(raw)
        else:
            continue
        if segments:
            return segments, f"captions:{track}"
    return None


def _download_audio(tmp: Path, timeout: float) -> Path:
    _run(
        _ytdlp(
            "--load-info-json", str(tmp / "info.json"), "-f", "bestaudio/best", "--max-filesize", "3G",
            "-o", str(tmp / "media.%(ext)s"),
        ),
        timeout,
        tmp,
    )  # fmt: skip
    media = [p for p in tmp.glob("media.*") if not p.name.endswith(".part")]
    if not media:
        raise VideoError("yt-dlp downloaded nothing")
    return media[0]


def audio_chunks(media: Path, tmp: Path, timeout: float) -> list[Path]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise AudioUnavailable(
            "Нет ffmpeg — видео без субтитров не расшифровать. Установите: winget install Gyan.FFmpeg",
            "ffmpeg not found — videos without captions are skipped. Install: winget install Gyan.FFmpeg",
        )
    out = tmp / "chunks"
    out.mkdir()
    _run(
        [
            ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(media), "-vn", "-ac", "1",
            "-ar", "16000", "-c:a", "libopus", "-b:a", "24k", "-f", "segment", "-segment_time", str(CHUNK_SEC),
            str(out / "chunk%04d.ogg"),
        ],
        timeout,
        tmp,
    )  # fmt: skip
    chunks = sorted(out.glob("chunk*.ogg"))
    if not chunks:
        raise VideoError("no audio track")
    return chunks


# ---------------------------------------------------------------- speech-to-text backends


class GroqBackend:
    def __init__(self, cfg: TranscriptionConfig) -> None:
        from ..auth.store import get_secret

        key = get_secret("groq_api_key")
        if not key:
            raise AudioUnavailable(
                "Нет ключа Groq (бесплатный: console.groq.com/keys) — выполните: m2o set-key groq",
                "No Groq API key (free at console.groq.com/keys) — run: m2o set-key groq",
            )
        register_secret(key)
        self.model = cfg.groq_model
        self.http = httpx.Client(timeout=300, headers={"Authorization": f"Bearer {key}"}, follow_redirects=False)

    def transcribe(self, audio: Path) -> list[Segment]:
        for _ in range(5):
            try:
                response = self.http.post(
                    GROQ_URL,
                    data={"model": self.model, "response_format": "verbose_json", "temperature": "0"},
                    files={"file": (audio.name, audio.read_bytes(), "audio/ogg")},
                )
            except httpx.HTTPError as exc:
                raise VideoError(f"Groq: {type(exc).__name__}") from None
            if response.status_code == 429:
                wait = float(response.headers.get("retry-after") or 60)
                if wait > 300:
                    raise AudioUnavailable(
                        f"Лимит Groq исчерпан (ждать {wait / 60:.0f} мин) — остальное в следующий раз",
                        f"Groq rate limit reached (retry in {wait / 60:.0f} min) — the rest waits for the next run",
                    )
                time.sleep(wait)
                continue
            if response.status_code in (401, 403):
                raise AudioUnavailable("Groq отклонил ключ — m2o set-key groq", "Groq rejected the key — set-key groq")
            if response.status_code != 200:
                raise VideoError(f"Groq HTTP {response.status_code}")
            return [
                Segment(float(s["start"]), float(s["end"]), str(s["text"]).strip())
                for s in response.json().get("segments") or []
                if str(s.get("text") or "").strip()
            ]
        raise AudioUnavailable("Groq: слишком много запросов", "Groq: too many requests")


class LocalBackend:
    def __init__(self, cfg: TranscriptionConfig) -> None:
        try:
            from faster_whisper import WhisperModel  # type: ignore[import-not-found]
        except ImportError:
            raise AudioUnavailable(
                "Локальная расшифровка не установлена: uv sync --extra local-whisper",
                "Local transcription is not installed: uv sync --extra local-whisper",
            ) from None
        self.model = WhisperModel(cfg.local_model, device=cfg.device, compute_type="default")

    def transcribe(self, audio: Path) -> list[Segment]:
        segments, _ = self.model.transcribe(str(audio), vad_filter=True)
        return [Segment(s.start, s.end, s.text.strip()) for s in segments if s.text.strip()]


def make_audio_backend(cfg: TranscriptionConfig) -> AudioBackend:
    return GroqBackend(cfg) if cfg.backend == "groq" else LocalBackend(cfg)


# ---------------------------------------------------------------- pipeline


def video_jobs(state: State) -> list[Video]:
    """Distinct videos of all courses; videos of small topics (curated lectures) before big recording archives."""
    per_topic = []
    for course in state.courses():
        modules = state.modules(int(course["id"]))
        for section in course.get("sections") or []:
            items = [modules[m] for m in section.get("modules") or [] if m in modules]
            per_topic.append(topic_videos(state, section, items))
    seen: dict[str, Video] = {}
    for videos in sorted(per_topic, key=len):
        for video in videos:
            seen.setdefault(video.key, video)
    # YouTube first: almost always has captions; Drive links are often documents, not videos
    return sorted(seen.values(), key=lambda v: not v.key.startswith("yt-"))


def _due(state: State, video: Video, out_dir: Path) -> bool:
    row = state.get_stage(f"video:{video.key}", STAGE)
    if row is None or row["version"] < VERSION:
        return True
    if row["status"] == "ok":
        return not (out_dir / f"{video.key}.md").is_file()
    return _attempts(row) < MAX_ATTEMPTS


def _attempts(row: Any) -> int:
    if row is None or row["status"] != "failed":
        return 0
    try:
        return int(json.loads(row["info"] or "{}").get("attempts", 1))
    except (ValueError, AttributeError):
        return 1


def _transcribe_one(
    video: Video, cfg: TranscriptionConfig, tmp: Path, audio: Callable[[], AudioBackend]
) -> tuple[list[Segment], str]:
    if video.url:
        info = _info(video.url, tmp, cfg.timeout_sec)
        captions = fetch_captions(info, tmp, cfg.timeout_sec)
        if captions:
            return captions
        if float(info.get("duration") or 0) > cfg.max_duration_min * 60:
            raise VideoError(f"longer than {cfg.max_duration_min} min and has no captions")
        backend = audio()  # may raise AudioUnavailable before anything is downloaded
        media = _download_audio(tmp, cfg.timeout_sec)
    elif video.path is not None:
        backend = audio()
        media = video.path
    else:
        raise VideoError("neither URL nor file")
    segments: list[Segment] = []
    for i, chunk in enumerate(audio_chunks(media, tmp, cfg.timeout_sec)):
        offset = i * CHUNK_SEC
        segments += [Segment(s.start + offset, s.end + offset, s.text) for s in backend.transcribe(chunk)]
    if not segments:
        raise VideoError("no speech recognised")
    return segments, cfg.backend


def transcribe_pending(
    state: State,
    settings: Settings,
    *,
    audio_factory: Callable[[TranscriptionConfig], AudioBackend] = make_audio_backend,
    on_event: Callable[[str], None] = log.info,
) -> TranscribeReport:
    cfg = settings.transcription
    out_dir = secure_mkdir(settings.transcripts_dir)
    jobs = video_jobs(state)
    todo = [v for v in jobs if _due(state, v, out_dir)]
    report = TranscribeReport(cached=len(jobs) - len(todo))
    backend: AudioBackend | None = None

    def audio() -> AudioBackend:
        nonlocal backend
        if report.audio_blocked:
            raise AudioUnavailable(report.audio_blocked, report.audio_blocked)
        if backend is None:
            backend = audio_factory(cfg)
        return backend

    attempted = 0
    for video in todo:
        if attempted >= cfg.max_videos_per_run:
            break
        item = f"video:{video.key}"
        with tempfile.TemporaryDirectory(dir=secure_mkdir(data_dir() / "tmp")) as tmp:
            try:
                segments, source = _transcribe_one(video, cfg, Path(tmp), audio)
            except AudioUnavailable as exc:
                report.audio_blocked = exc.en  # leave the video pending; captions of other videos still work
                continue
            except (VideoError, M2OError, OSError, ValueError) as exc:
                reason = exc.en if isinstance(exc, M2OError) else str(exc)
                attempted += 1
                attempts = _attempts(state.get_stage(item, STAGE)) + 1
                state.set_stage(item, STAGE, "failed", VERSION, json.dumps({"error": reason, "attempts": attempts}))
                state.commit()
                report.failed.append((video.title, reason))
                continue
        attempted += 1
        secure_write_text(out_dir / f"{video.key}.srt", to_srt(segments))
        secure_write_text(out_dir / f"{video.key}.md", to_markdown(segments))
        state.set_stage(item, STAGE, "ok", VERSION, json.dumps({"source": source}))
        state.commit()
        report.done += 1
        if source.startswith("captions"):
            report.from_captions += 1
        else:
            report.from_audio += 1
        on_event(f"🎙 {video.title}")
    report.pending_left = sum(1 for v in todo if _due(state, v, out_dir))
    return report
