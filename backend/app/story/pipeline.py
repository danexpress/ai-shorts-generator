"""Scene-by-scene rendering for the light editor: every scene is its own cached clip.

A scene's clip (picture, pan/zoom, its stretch of voice and its captions) is cached
by a hash of everything that goes into it: the spoken text and voice, the trim, the
picture, the style and the quality. Nothing about the scene's position is in that
hash, so reordering scenes never re-renders one, and editing a scene re-renders only
that scene.

The final Short joins the cached clips without re-encoding them:

  title head   the first 2 seconds of the first scene, re-encoded with the title card
               (every clip has a keyframe at 2 s and is stored in two parts, 0-2 s
               and the rest, so the head can be swapped in)
  scene clips  stream-copied, in order, hard cuts between scenes
  outro        0.8 s of the last scene's picture without captions, while the music
               swells (kept within 60 seconds when the voice is)

The audio track is built separately from the scenes' cached speech, normalized to
about -14 LUFS, mixed with music and encoded once, so it never drifts against the
copied video.

Previews use the same scene inputs at 540x960 with fast settings, with the scene's
audio inside the clip; "Preview all" joins the scene previews.
"""

import logging
import math
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..captions.chunking import apply_min_duration, chunk_words
from ..captions.formats import build_ass
from ..captions.presets import FONTS_DIR
from ..renderer import RenderFailed, caption_workdir, fill_filter
from . import audio, cache
from .music import bed_gain, music_filter
from .presets import StylePreset
from .scenes import trimmed
from .script import MAX_SECONDS, SCENE_PAUSE
from .titlecard import OPTIONS, TITLE_SECONDS, with_title_card
from .visuals import DARKEN, FPS, MOTIONS, OVERSCAN

logger = logging.getLogger(__name__)

SEGMENT_VERSION = "segment-v1"
OUTRO = 0.8  # seconds after the last word: the music swells and fades, or silence


@dataclass(frozen=True)
class Quality:
    name: str
    width: int
    height: int
    preset: str
    crf: int


FINAL = Quality("final", 1080, 1920, "veryfast", 21)
PREVIEW = Quality("preview", 540, 960, "ultrafast", 30)
MOTION_NAMES = {"push-in": 0, "pull-out": 1, "drift-right": 2, "drift-up": 3}


@dataclass(frozen=True)
class Picture:
    """What is behind a scene: a still (`image`) or a looping video (`loop`)."""

    kind: str  # "image" | "loop"
    path: Path
    key: dict  # identifies the picture's content for cache keys
    darken: bool = True
    start: float = 0.0  # where a looping video starts


@dataclass
class ScenePlan:
    scene: dict
    words: list[dict]  # the kept words, timed from the start of the clip
    pcm: bytes  # the clip's audio: trimmed speech plus the pause, frame-exact
    frames: int
    picture: Picture
    style: StylePreset
    captions: bool
    speech_key: str  # digest of the voice cache entry
    trim: tuple[float, float]  # snapped cut (start, end) within the speech

    @property
    def seconds(self) -> float:
        return self.frames / FPS

    def key(self, quality: Quality) -> dict:
        return {
            "version": SEGMENT_VERSION,
            "speech": self.speech_key,
            "trim": list(self.trim),
            "picture": self.picture.key,
            "style": self.style.key(),
            "motion": self.motion(),
            "captions": self.captions,
            "quality": quality.name,
            "frames": self.frames,
        }

    def motion(self) -> int | None:
        """Index into MOTIONS, chosen by scene id (not position) for "varied"."""
        if self.style.motion == "none":
            return None
        if self.style.motion == "varied":
            return (self.scene["id"] - 1) % len(MOTIONS)
        return MOTION_NAMES[self.style.motion]


@dataclass
class Assembly:
    """The result of a final render: what was rendered, what came from the cache."""

    duration: float
    words: list[dict]
    rendered: list[int] = field(default_factory=list)
    cached: list[int] = field(default_factory=list)
    loudness: dict | None = None
    seconds: float = 0.0


def run(command: list[str], cwd=None, timeout=900):
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout, check=False, cwd=cwd
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RenderFailed("FFmpeg did not finish.") from exc
    if result.returncode:
        logger.warning("FFmpeg failed: %s", result.stderr[-600:])
        raise RenderFailed("The scene could not be rendered.")
    return result


def plan_scene(scene, pcm, meta, speech_key, picture, style, captions) -> ScenePlan:
    """Cut a scene's speech to its trim (snapped to words) and size its clip."""
    words, cut_start, cut_end = trimmed(
        meta["words"], meta["duration"], scene["trimStart"], scene["trimEnd"]
    )
    start = round(cut_start * audio.RATE) * 2
    end = round(cut_end * audio.RATE) * 2
    speech = pcm[start:end]
    frames = max(1, math.ceil(round((audio.seconds(speech) + SCENE_PAUSE) * FPS, 6)))
    padded = speech + audio.silence(frames / FPS - audio.seconds(speech))
    padded = padded[: round(frames / FPS * audio.RATE) * 2]
    return ScenePlan(
        scene, words, padded, frames, picture, style, captions, speech_key, (cut_start, cut_end)
    )


def scene_captions(words: list[dict], seconds: float, style: StylePreset) -> str | None:
    """ASS karaoke captions for one scene's words (times relative to the clip)."""
    if not words:
        return None
    preset = style.captions()
    timed = [{"text": w["text"], "start": w["start"], "end": w["end"]} for w in words]
    chunks = apply_min_duration(chunk_words(timed, OPTIONS), OPTIONS.min_duration, 0.0, seconds)
    return build_ass(chunks, preset, 0.0, OPTIONS)


def picture_filter(plan: ScenePlan, quality: Quality, frames: int, motion: int | None) -> str:
    width, height = quality.width, quality.height
    if plan.picture.kind == "loop":
        return (
            f"[0:v:0]{fill_filter(width, height)},fps={FPS},trim=end_frame={frames},"
            f"setpts=PTS-STARTPTS,{DARKEN + ',' if plan.picture.darken else ''}format=yuv420p[bg]"
        )
    big_w, big_h = round(width * OVERSCAN), round(height * OVERSCAN)
    if motion is None:
        zoom, x, y = "1", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    else:
        zoom, x, y = (e.format(p=f"(on/{frames})") for e in MOTIONS[motion])
    return (
        f"[0:v:0]scale={big_w}:{big_h}:force_original_aspect_ratio=increase,"
        f"crop={big_w}:{big_h},setsar=1,"
        f"zoompan=z='{zoom}':x='{x}':y='{y}':d={frames}:s={width}x{height}:fps={FPS},"
        f"trim=end_frame={frames},setpts=PTS-STARTPTS,fps={FPS},{DARKEN},format=yuv420p[bg]"
    )


def picture_inputs(picture: Picture) -> list[str]:
    if picture.kind == "loop":
        seek = ["-ss", f"{picture.start:.3f}"] if picture.start else []
        return ["-stream_loop", "-1", *seek, "-i", str(picture.path)]
    return ["-loop", "1", "-framerate", str(FPS), "-i", str(picture.path)]


def video_args(quality: Quality) -> list[str]:
    # Identical settings for every clip, so the joined parts stream-copy cleanly; a
    # keyframe every 2 s lets the title head replace exactly the first 2 seconds.
    return [
        *["-c:v", "libx264", "-preset", quality.preset, "-crf", str(quality.crf)],
        *["-pix_fmt", "yuv420p", "-r", str(FPS), "-video_track_timescale", "15360"],
        *["-force_key_frames", "expr:gte(t,n_forced*2)", "-x264-params", "scenecut=0", "-bf", "0"],
    ]


def encode(
    ffmpeg,
    plan: ScenePlan,
    quality: Quality,
    destination: Path,
    *,
    ass=None,
    audio_wav=None,
    frames=None,
    motion="scene",
):
    """One clip of a scene's picture (optionally captions and audio) to `destination`."""
    frames = frames or plan.frames
    motion = plan.motion() if motion == "scene" else motion
    inputs = picture_inputs(plan.picture)
    if audio_wav:
        inputs += ["-i", str(audio_wav)]
    graph = [picture_filter(plan, quality, frames, motion)]
    workdir, ass_filter = (None, None)
    if ass:
        workdir, ass_filter = caption_workdir(destination.parent, ass, FONTS_DIR)
    graph.append(f"[bg]{ass_filter}[v]" if ass_filter else "[bg]null[v]")
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *inputs]
    command += ["-filter_complex", ";".join(graph), "-map", "[v]"]
    if audio_wav:
        command += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]
    command += ["-frames:v", str(frames), *video_args(quality)]
    command += ["-movflags", "+faststart", str(destination.resolve())]
    try:
        run(command, cwd=workdir.name if workdir else None)
    finally:
        if workdir:
            workdir.cleanup()
    if not destination.is_file() or destination.stat().st_size == 0:
        raise RenderFailed("The scene could not be rendered.")


def split_at_title(ffmpeg, source: Path, first: Path, rest: Path):
    """Cut a clip at 2 s (a forced keyframe) without re-encoding: 0-2 s and the rest."""
    head = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source)]
    run(head + ["-t", f"{TITLE_SECONDS:.3f}", "-c", "copy", str(first)])
    tail = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{TITLE_SECONDS:.3f}"]
    run(tail + ["-i", str(source), "-c", "copy", "-avoid_negative_ts", "make_zero", str(rest)])


def segment_parts(settings, ffmpeg, plan: ScenePlan) -> tuple[list[Path], bool]:
    """The final-quality clip of a scene as its cached parts; (parts, was cached)."""
    key = plan.key(FINAL)
    whole = cache.file_path(settings.media_dir, "segments", key, ".mp4")
    first = whole.with_name(whole.stem + "-a.mp4")
    rest = whole.with_name(whole.stem + "-b.mp4")
    long_enough = plan.frames > round(TITLE_SECONDS * FPS)
    parts = [first, rest] if long_enough else [whole]
    if all(p.is_file() for p in parts):
        for p in parts:
            cache.touch(p)
        return parts, True
    whole.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=whole.parent) as work:
        draft = Path(work) / "scene.mp4"
        ass = scene_captions(plan.words, plan.seconds, plan.style) if plan.captions else None
        encode(ffmpeg, plan, FINAL, draft, ass=ass)
        if long_enough:
            split_at_title(ffmpeg, draft, Path(work) / "a.mp4", Path(work) / "b.mp4")
            (Path(work) / "a.mp4").replace(first)
            (Path(work) / "b.mp4").replace(rest)
        else:
            draft.replace(whole)
    return parts, False


def preview_clip(settings, ffmpeg, plan: ScenePlan) -> tuple[Path, bool]:
    """A quick 540x960 clip of one scene with its audio; (path, was cached)."""
    key = plan.key(PREVIEW)
    path = cache.file_path(settings.media_dir, "previews", key, ".mp4")
    if path.is_file():
        cache.touch(path)
        return path, True
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as work:
        wav = Path(work) / "scene.wav"
        audio.write_wav(wav, plan.pcm)
        draft = Path(work) / "preview.mp4"
        ass = scene_captions(plan.words, plan.seconds, plan.style) if plan.captions else None
        encode(ffmpeg, plan, PREVIEW, draft, ass=ass, audio_wav=wav)
        draft.replace(path)
    return path, False


def preview_all(settings, ffmpeg, clips: list[Path]) -> Path:
    """The scene previews joined in order (cached by the list of clips)."""
    path = cache.file_path(settings.media_dir, "previews", [p.name for p in clips], ".mp4")
    if path.is_file():
        cache.touch(path)
        return path
    with tempfile.TemporaryDirectory(dir=path.parent) as work:
        listing = Path(work) / "list.txt"
        listing.write_text("".join(f"file '{p.resolve()}'\n" for p in clips), "utf-8")
        draft = Path(work) / "all.mp4"
        command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat"]
        command += ["-safe", "0", "-i", str(listing), "-c", "copy", "-movflags", "+faststart"]
        run(command + [str(draft)])
        draft.replace(path)
    return path


def title_head(settings, ffmpeg, plan: ScenePlan, part: Path, title: str, frames: int) -> Path:
    """The first scene's opening (its first part) re-encoded with the title card."""
    preset = plan.style.captions()
    key = {"head": part.name, "title": title, "style": plan.style.key(), "frames": frames}
    path = cache.file_path(settings.media_dir, "segments", key, ".mp4")
    if path.is_file():
        cache.touch(path)
        return path
    base = build_ass([], preset, 0.0, OPTIONS)
    ass = with_title_card(base, title, preset, min(TITLE_SECONDS, frames / FPS))
    with tempfile.TemporaryDirectory(dir=path.parent) as work:
        workdir, ass_filter = caption_workdir(Path(work), ass, FONTS_DIR)
        draft = Path(work) / "head.mp4"
        command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(part.resolve())]
        command += ["-vf", ass_filter, "-an", "-frames:v", str(frames), *video_args(FINAL)]
        try:
            run(command + [str(draft.resolve())], cwd=workdir.name)
        finally:
            workdir.cleanup()
        draft.replace(path)
    return path


def outro(settings, ffmpeg, plan: ScenePlan, frames: int) -> Path:
    """`frames` of the last scene's picture without captions, held still."""
    key = {"outro": plan.picture.key, "frames": frames, "version": SEGMENT_VERSION}
    path = cache.file_path(settings.media_dir, "segments", key, ".mp4")
    if path.is_file():
        cache.touch(path)
        return path
    with tempfile.TemporaryDirectory(dir=path.parent) as work:
        draft = Path(work) / "outro.mp4"
        encode(ffmpeg, plan, FINAL, draft, frames=frames, motion=None)
        draft.replace(path)
    return path


def outro_frames(voice_seconds: float) -> int:
    """The outro after the last scene, kept so a voice under 60 s stays under 60 s."""
    seconds = OUTRO
    if voice_seconds <= MAX_SECONDS:
        seconds = min(OUTRO, MAX_SECONDS - voice_seconds)
    return max(0, math.floor(round(seconds * FPS, 6)))


def assemble(
    settings,
    ffmpeg,
    plans: list[ScenePlan],
    destination: Path,
    *,
    title: str | None = None,
    music: Path | None = None,
    on_progress=None,
) -> Assembly:
    """Render (or reuse) every scene's clip and join them into the final Short."""
    started = time.monotonic()
    result = Assembly(duration=0.0, words=[])
    listing, clock = [], 0.0
    for index, plan in enumerate(plans):
        parts, hit = segment_parts(settings, ffmpeg, plan)
        (result.cached if hit else result.rendered).append(plan.scene["id"])
        if index == 0 and title:
            head_frames = min(plan.frames, round(TITLE_SECONDS * FPS))
            parts = [title_head(settings, ffmpeg, plan, parts[0], title, head_frames), *parts[1:]]
        listing += parts
        result.words += [
            {
                **w,
                "start": round(clock + w["start"], 3),
                "end": round(clock + w["end"], 3),
                "scene": plan.scene["id"],
            }
            for w in plan.words
        ]
        clock += plan.seconds
        if on_progress:
            on_progress((index + 1) / (len(plans) + 1))
    voice_seconds = clock
    tail = outro_frames(voice_seconds)
    if tail:
        listing.append(outro(settings, ffmpeg, plans[-1], tail))
    duration = round(voice_seconds + tail / FPS, 3)
    with tempfile.TemporaryDirectory(dir=destination.parent) as work:
        work = Path(work)
        joined = b"".join(plan.pcm for plan in plans) + audio.silence(tail / FPS)
        audio.write_wav(work / "raw.wav", joined)
        result.loudness = audio.normalize(ffmpeg, work / "raw.wav", work / "voice.wav")
        (work / "list.txt").write_text("".join(f"file '{p.resolve()}'\n" for p in listing), "utf-8")
        command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
        command += ["-f", "concat", "-safe", "0", "-i", str(work / "list.txt")]
        command += ["-i", str(work / "voice.wav")]
        graph = [
            (
                f"[1:a:0]aresample=48000,aformat=channel_layouts=stereo,"
                f"apad=whole_dur={duration:.3f}[voice]"
            )
        ]
        if music:
            command += ["-stream_loop", "-1", "-i", str(music)]
            graph.append(music_filter(2, bed_gain(ffmpeg, music), voice_seconds, duration))
            graph.append(
                "[voice][music]amix=inputs=2:duration=first:normalize=0:dropout_transition=0,"
                "alimiter=limit=0.89:level=false[a]"
            )
        else:
            graph.append("[voice]anull[a]")
        command += ["-filter_complex", ";".join(graph), "-map", "0:v:0", "-map", "[a]"]
        command += ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
        command += ["-t", f"{duration:.3f}", "-movflags", "+faststart", str(destination.resolve())]
        run(command, timeout=1800)
    if not destination.is_file() or destination.stat().st_size == 0:
        raise RenderFailed("The Short could not be assembled.")
    result.duration, result.seconds = duration, round(time.monotonic() - started, 3)
    logger.info(
        "Assembled story: %d scene(s), %.1fs, %d rendered, %d from cache, in %.1fs",
        len(plans),
        duration,
        len(result.rendered),
        len(result.cached),
        result.seconds,
    )
    return result
