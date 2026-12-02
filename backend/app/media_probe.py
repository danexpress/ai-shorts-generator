"""Inspect an uploaded source on the server: the real container, codecs and duration.

Browser-reported metadata is only a hint. Quotas, charges and limits use what this
probe measures, and a file that is not a decodable video is rejected.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

from .errors import ApiError
from .media_limits import MAX_SOURCE_DURATION_SEC, MIN_SOURCE_DURATION_SEC
from .renderer import ffmpeg_path

# ffprobe/ffmpeg demuxer names: MP4 and MOV share one demuxer; WebM is Matroska's.
ALLOWED_CONTAINERS = ("mov,mp4", "matroska,webm")
ALLOWED_VIDEO_CODECS = {"h264", "hevc", "vp8", "vp9", "av1", "mpeg4", "prores"}
PROBE_TIMEOUT = 60


def _ffprobe(path: Path) -> dict:
    result = subprocess.run(
        [
            shutil.which("ffprobe"),
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=PROBE_TIMEOUT,
        check=False,
    )
    data = json.loads(result.stdout or "{}")
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not video or "format" not in data:
        raise ValueError("no video stream")
    numerator, denominator = (video.get("avg_frame_rate") or "0/1").split("/")
    fps = float(numerator) / float(denominator) if float(denominator) else 0.0
    return {
        "format": data["format"].get("format_name", ""),
        "duration": float(data["format"].get("duration") or 0),
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "fps": fps,
        "video_codec": video.get("codec_name", ""),
        "audio_codec": audio.get("codec_name") if audio else None,
    }


def _ffmpeg_header(path: Path, ffmpeg: str) -> dict:
    """Fallback when ffprobe is not installed: parse `ffmpeg -i` (bundled with the app)."""
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path)],
        capture_output=True,
        text=True,
        timeout=PROBE_TIMEOUT,
        check=False,
    )
    text = result.stderr.split("Output #")[0]
    container = re.search(r"Input #0, ([\w,]+), from", text)
    duration = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", text)
    video = re.search(r"Stream #\S+: Video: (\w+).*?, (\d{2,5})x(\d{2,5})", text)
    fps = re.search(r"Stream #\S+: Video: .*?(\d+(?:\.\d+)?) fps", text)
    audio = re.search(r"Stream #\S+: Audio: (\w+)", text)
    if not container or not duration or not video:
        raise ValueError("unreadable header")
    return {
        "format": container[1],
        "duration": int(duration[1]) * 3600 + int(duration[2]) * 60 + float(duration[3]),
        "width": int(video[2]),
        "height": int(video[3]),
        "fps": float(fps[1]) if fps else 0.0,
        "video_codec": video[1],
        "audio_codec": audio[1] if audio else None,
    }


def _decodes(path: Path, ffmpeg: str) -> bool:
    """The first video frame actually decodes (catches truncated or disguised files)."""
    result = subprocess.run(
        [ffmpeg, "-v", "error", "-xerror", "-i", str(path), "-map", "0:v:0"]
        + ["-frames:v", "1", "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=PROBE_TIMEOUT,
        check=False,
    )
    return result.returncode == 0


def probe_source(
    path: Path, ffmpeg_binary: str | None = None, declared: dict | None = None
) -> dict:
    """Measured media facts for an uploaded source, or ApiError if it is not acceptable.

    `declared` (what the browser reported) is deliberately ignored here; it exists so test
    doubles can stand in for ffprobe when tests upload placeholder bytes.
    """
    ffmpeg = ffmpeg_path(ffmpeg_binary)
    try:
        info = _ffprobe(path) if shutil.which("ffprobe") else _ffmpeg_header(path, ffmpeg)
        if not _decodes(path, ffmpeg):
            raise ValueError("does not decode")
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired, json.JSONDecodeError):
        raise ApiError(
            "UNSUPPORTED_MEDIA", "This file isn't a readable MP4, MOV or WebM video.", 415
        ) from None
    validate_probed(info)
    return info


def validate_probed(info: dict) -> None:
    if not any(info["format"].startswith(prefix) for prefix in ALLOWED_CONTAINERS):
        raise ApiError("UNSUPPORTED_MEDIA", "Upload an MP4, MOV or WebM video.", 415)
    if info["video_codec"] not in ALLOWED_VIDEO_CODECS:
        raise ApiError(
            "UNSUPPORTED_MEDIA",
            "This video codec isn't supported. Export as H.264, HEVC, VP9 or AV1.",
            415,
        )
    if not info["audio_codec"] or not info["width"] or not info["height"]:
        raise ApiError("MEDIA_PROBE_FAILED", "Readable video and audio streams are required.", 422)
    if max(info["width"], info["height"]) > 7680 or info["fps"] > 120:
        raise ApiError(
            "UNSUPPORTED_MEDIA", "Video dimensions or frame rate exceed the limits.", 415
        )
    if info["duration"] > MAX_SOURCE_DURATION_SEC:
        raise ApiError("SOURCE_TOO_LONG", "Sources can be up to 3 hours.", 422)
    if info["duration"] < MIN_SOURCE_DURATION_SEC:
        raise ApiError("SOURCE_TOO_SHORT", "Sources must have at least 30 seconds of video.", 422)
