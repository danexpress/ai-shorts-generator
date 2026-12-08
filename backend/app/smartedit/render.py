"""Render an EDL: subtitles retimed through the cut map, then one FFmpeg pass."""

import logging
import subprocess
import time
from pathlib import Path

from ..captions.presets import FONTS_DIR
from ..renderer import RenderFailed, caption_workdir, ffmpeg_path
from . import subtitles
from .compile import Quality, build
from .edl import EDL
from .styles import get_style

logger = logging.getLogger(__name__)


def caption_chunks(edl: EDL, words: list[dict]) -> list[dict]:
    """Caption lines in output time: words that survive the cuts, regrouped."""
    if not edl.subtitles.enabled:
        return []
    return subtitles.chunks_for(edl, words, get_style(edl.subtitles.preset))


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
    faces: dict | None = None,
    sizes: dict[str, tuple[int, int]] | None = None,
) -> tuple[float, dict | None]:
    """Render to `destination`; returns (seconds taken, caption snapshot). `faces` and
    `sizes` (overlay asset dimensions) let subtitles move clear of faces and insets."""
    ass, snapshot, notes = subtitles.build(edl, words, faces, sizes, disclosure)
    for note in notes:
        logger.info("%s", note)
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
