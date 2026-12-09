"""Render an EDL: subtitles retimed through the cut map, then one FFmpeg pass."""

import json
import logging
import re
import subprocess
import time
from pathlib import Path

from ..captions.presets import FONTS_DIR
from ..renderer import RenderFailed, caption_workdir, ffmpeg_path
from . import subtitles
from .compile import AudioPlan, Quality, build, measure_command
from .edl import EDL, CutMap
from .styles import get_style

logger = logging.getLogger(__name__)
MEASURED = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.DOTALL)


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


RENDER_VERSION = "smartedit-render-v1"  # bump when output for the same inputs changes


def render_key(edl: EDL, words, quality: Quality, files: dict, extra: dict) -> str:
    """What a render depends on, hashed: the EDL, the words, the quality, each asset's
    content hash, the subtitle style, the source and anything else that shows (disclosure,
    hook, faces). The same key means the same video, so the file can be reused."""
    import hashlib
    import json

    from .styles import get_style

    payload = {
        "v": RENDER_VERSION,
        "edl": edl.model_dump(mode="json"),
        "words": [[w["id"], w["text"], w["start"], w["end"]] for w in words],
        "quality": quality.name,
        "assets": files,
        "style": get_style(edl.subtitles.preset).model_dump(),
        **extra,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def audio_plan(settings, edl: EDL, words, source: Path, ffmpeg: str, audible: bool) -> AudioPlan:
    """The gain that brings the speech to the target loudness (-14 LUFS), measured from an
    audio-only pass, and a music bed (if any) set `under_voice_db` below that speech.
    A bed 18 dB under adds under 0.1 LU, so the mix lands on target too."""
    from ..story import audio as story_audio
    from ..story import music as library

    plan = AudioPlan()
    command = measure_command(edl, str(source.resolve()), ffmpeg, audible, None)
    result = subprocess.run(command, capture_output=True, text=True, timeout=1800, check=False)
    match = MEASURED.search(result.stderr)
    speech = None
    if match:
        try:
            speech = float(json.loads(match.group())["input_i"])
        except (KeyError, ValueError):
            speech = None
    target = edl.audio.target_lufs
    if speech is not None and speech > -70:
        plan.gain_db = max(-20.0, min(20.0, target - speech))
        plan.extra = {"measured_lufs": round(speech, 2)}
    if edl.audio.music:
        track = library.resolve(settings, edl.audio.music.track)
        if track is None:
            raise RenderFailed(f"Music track {edl.audio.music.track!r} isn't in the library.")
        try:
            music = float(story_audio.measure(ffmpeg, track)["input_i"])
        except (KeyError, ValueError, story_audio.AudioFailed):
            music = -70.0
        plan.music = str(track)
        voice = speech if speech is not None and speech > -70 else target
        if music > -70:
            plan.music_gain_db = voice - edl.audio.music.under_voice_db - music
        heard = CutMap(edl.segments).words(words)
        plan.voice_end = heard[-1]["end"] if heard else CutMap(edl.segments).duration
    return plan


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
    hook: dict | None = None,
) -> tuple[float, dict | None]:
    """Render to `destination`; returns (seconds taken, caption snapshot). `faces` and
    `sizes` (overlay asset dimensions) let subtitles move clear of faces and insets.

    Audio: one quick audio-only pass measures the mix, then the single full pass applies
    the gain (with a limiter), the ducked music bed and the cut fades."""
    started = time.monotonic()
    ass, snapshot, notes = subtitles.build(edl, words, faces, sizes, disclosure, hook)
    for note in notes:
        logger.info("%s", note)
    executable = ffmpeg_path(settings.ffmpeg_binary, need_subtitles=bool(ass))
    audible = has_audio(source, executable)
    plan = audio_plan(settings, edl, words, Path(source), executable, audible)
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
        audible,
        assets,
        plan,
    )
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
