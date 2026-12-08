"""Render an EDL: subtitles retimed through the cut map, then one FFmpeg pass."""

import logging
import subprocess
import time
from pathlib import Path

from ..captions.chunking import ChunkOptions, apply_min_duration, chunk_words
from ..captions.formats import build_ass, with_disclosure
from ..captions.presets import FONTS_DIR, get_preset
from ..renderer import RenderFailed, caption_workdir, ffmpeg_path
from .compile import Quality, build
from .edl import EDL, CutMap

logger = logging.getLogger(__name__)


def caption_chunks(edl: EDL, words: list[dict]) -> list[dict]:
    """Caption chunks in output time: words that survive the cuts, regrouped."""
    if not edl.subtitles.enabled:
        return []
    cut_map = CutMap(edl.segments)
    heard = [
        {"text": w["text"], "start": w["start"], "end": w["end"]} for w in cut_map.words(words)
    ]
    options = ChunkOptions(max_words=edl.subtitles.words_per_line, remove_fillers=True)
    chunks = chunk_words(heard, options)
    return apply_min_duration(chunks, options.min_duration, 0.0, cut_map.duration)


def subtitles_ass(edl: EDL, words: list[dict], disclosure: dict | None = None):
    """(ASS text or None, caption snapshot or None) for this edit."""
    chunks = caption_chunks(edl, words)
    preset = get_preset(edl.subtitles.preset)
    ass = build_ass(chunks, preset, 0.0) if chunks else None
    if disclosure:
        ass = with_disclosure(ass, disclosure["text"], disclosure["end"], preset.id)
    snapshot = {"preset": preset.id, "clipStart": 0.0, "chunks": chunks} if chunks else None
    return ass, snapshot


def has_audio(path: Path, ffmpeg: str) -> bool:
    """Whether the file has an audio stream (asked of FFmpeg: importing PyAV next to
    OpenCV loads two copies of FFmpeg's device library in one process on macOS)."""
    try:
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", str(path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return True  # FFmpeg reports the real problem when rendering
    return "Audio:" in result.stderr


def render_edl(
    settings,
    edl: EDL,
    words: list[dict],
    source: Path,
    destination: Path,
    quality: Quality,
    disclosure: dict | None = None,
    assets: dict[str, tuple[str, str]] | None = None,
) -> tuple[float, dict | None]:
    """Render to `destination`; returns (seconds taken, caption snapshot)."""
    ass, snapshot = subtitles_ass(edl, words, disclosure)
    executable = ffmpeg_path(settings.ffmpeg_binary, need_subtitles=bool(ass))
    destination.parent.mkdir(parents=True, exist_ok=True)
    workdir, ass_filter = (None, None)
    if ass:
        workdir, ass_filter = caption_workdir(destination.parent, ass, FONTS_DIR)
    command = build(
        edl,
        str(Path(source).resolve()),
        str(Path(destination).resolve()),
        quality,
        executable,
        ass_filter,
        has_audio(source, executable),
        assets,
    )
    started = time.monotonic()
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
            cwd=workdir.name if workdir else None,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RenderFailed("The Smart Edit render did not finish.") from exc
    finally:
        if workdir:
            workdir.cleanup()
    if result.returncode or not destination.is_file() or destination.stat().st_size == 0:
        logger.warning("Smart Edit render failed: %s", result.stderr[-800:])
        destination.unlink(missing_ok=True)
        raise RenderFailed("The Smart Edit render failed.")
    seconds = time.monotonic() - started
    logger.info("Rendered %s (%s) in %.1fs", destination.name, quality.name, seconds)
    return seconds, snapshot
