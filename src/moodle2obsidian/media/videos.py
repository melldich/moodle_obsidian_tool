"""Find the videos of a topic: lecture links (YouTube, Drive, …), embedded players and uploaded media files."""

from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..state.db import State

VIDEO_HOSTS = ("youtube.com", "youtu.be", "vimeo.com", "drive.google.com", "panopto", "kaltura", "loom.com")
_URL = re.compile(r"https?://[^\s)<>\]\"']+")
_YOUTUBE_ID = re.compile(r"(?:[?&]v=|youtu\.be/|/embed/|/shorts/|/live/)([\w-]{11})(?![\w-])")
_DRIVE_ID = re.compile(r"(?:/file/d/|[?&]id=)([\w-]{10,})")


@dataclass(frozen=True)
class Video:
    key: str  # file-safe and stable: yt-<id>, gd-<id>, url-<hash>, file-<sha256 prefix>
    title: str
    url: str | None = None
    path: Path | None = None


def video_from_url(url: str, title: str) -> Video | None:
    """A canonical Video for a link to a single video, or None (channels, playlists, other sites)."""
    url = html.unescape(url).rstrip(".,;")
    if not any(host in url for host in VIDEO_HOSTS):
        return None
    if "youtu" in url:
        match = _YOUTUBE_ID.search(url)
        return Video(f"yt-{match[1]}", title, f"https://www.youtube.com/watch?v={match[1]}") if match else None
    if "drive.google.com" in url:
        match = _DRIVE_ID.search(url)
        return Video(f"gd-{match[1]}", title, f"https://drive.google.com/file/d/{match[1]}/view") if match else None
    return Video("url-" + hashlib.sha256(url.encode()).hexdigest()[:16], title, url)


def topic_videos(state: State, section: dict[str, Any], items: list[dict[str, Any]]) -> list[Video]:
    """Every distinct video of a topic, in course order."""
    found: dict[str, Video] = {}

    def add(video: Video | None) -> None:
        if video is not None and video.key not in found:
            found[video.key] = video

    for url in _URL.findall(str(section.get("summary") or "")):
        add(video_from_url(url, str(section.get("name") or "")))
    for module in items:
        name = str(module.get("name") or module.get("modname") or "")
        for content in module.get("contents") or []:
            if content.get("type") == "url":
                add(video_from_url(str(content.get("fileurl") or ""), name))
        html_parts = [str(module.get("description") or "")]
        for row in state.files_for_module(int(module["id"])):
            mimetype = str(row["mimetype"] or "")
            if mimetype.startswith(("video/", "audio/")):
                title = f"{name} — {row['filename']}"
                add(Video(f"file-{str(row['sha256'])[:32]}", title, path=Path(row["local_path"])))
            elif str(row["filename"]).lower().endswith((".html", ".htm")):
                try:
                    html_parts.append(Path(row["local_path"]).read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    continue
        for url in _URL.findall("\n".join(html_parts)):
            add(video_from_url(url, name))
    return list(found.values())
