"""Compile an EDL into one FFmpeg command (a single filter_complex pass).

- Each segment is its own input with fast input seeking (`-ss` before `-i`), so a
  montage never decodes the footage between its segments.
- Video is cut on exact frame numbers derived from the cut map, so however many shots
  and segments there are, picture and sound stay in sync (no per-cut rounding drift).
- Each shot is a crop (zoom = a smaller crop window) scaled to the canvas; a split shot
  stacks two 9:8 crops. A "smooth" shot pans from the previous position over 0.4 s.
- Audio gets a short fade in/out at every cut (no pops) and the pieces are joined.
- Subtitles (ASS) are burned in last with libass.
"""

import math
from dataclasses import dataclass, field

from .edl import EDL, CutMap, Overlay, Shot

PAN_SECONDS = 0.4


@dataclass(frozen=True)
class Quality:
    name: str
    width: int
    height: int
    preset: str
    crf: int
    audio_bitrate: str


PREVIEW = Quality("preview", 480, 854, "ultrafast", 28, "96k")
FINAL = Quality("final", 1080, 1920, "veryfast", 20, "160k")
QUALITIES = {"preview": PREVIEW, "final": FINAL}


def even(value: float) -> int:
    return max(2, int(value) // 2 * 2)


def crop_box(width, height, aspect, zoom, cx, cy) -> tuple[int, int, int, int]:
    """(w, h, x, y) in source pixels of an `aspect` (w/h) crop at `zoom`, centred on
    (cx, cy) and kept inside the frame."""
    if width / height > aspect:
        crop_h = height / zoom
        crop_w = crop_h * aspect
    else:
        crop_w = width / zoom
        crop_h = crop_w / aspect
    crop_w, crop_h = even(min(crop_w, width)), even(min(crop_h, height))
    x = min(max(cx * width - crop_w / 2, 0), width - crop_w)
    y = min(max(cy * height - crop_h / 2, 0), height - crop_h)
    return crop_w, crop_h, int(x), int(y)


def shot_filter(
    edl: EDL, shot: Shot, previous: Shot | None, out_w: int, out_h: int, tag: str = "x"
) -> str:
    width, height = edl.source.width, edl.source.height
    f = shot.framing
    if f.target == "split":
        half = even(out_h / 2)
        top = crop_box(width, height, out_w / half, f.zoom, f.cx, f.cy)
        cx2 = 0.5 if f.cx2 is None else f.cx2
        cy2 = f.cy if f.cy2 is None else f.cy2
        bottom = crop_box(width, height, out_w / half, f.zoom, cx2, cy2)
        return (
            f"split=2[t{tag}][b{tag}];"
            f"[t{tag}]crop={top[0]}:{top[1]}:{top[2]}:{top[3]},scale={out_w}:{half},setsar=1[tt{tag}];"
            f"[b{tag}]crop={bottom[0]}:{bottom[1]}:{bottom[2]}:{bottom[3]},"
            f"scale={out_w}:{out_h - half},setsar=1[bb{tag}];[tt{tag}][bb{tag}]vstack=inputs=2"
        )
    w, h, x, y = crop_box(width, height, out_w / out_h, f.zoom, f.cx, f.cy)
    if (
        f.ease == "smooth"
        and previous is not None
        and previous.framing.target != "split"
        and abs(previous.framing.zoom - f.zoom) < 1e-6
    ):
        _, _, px, py = crop_box(
            width, height, out_w / out_h, f.zoom, previous.framing.cx, previous.framing.cy
        )
        ease = f"(1-cos(PI*min(t/{PAN_SECONDS},1)))/2"  # smoothstep-like, 0 -> 1
        return f"crop={w}:{h}:'{px}+({x - px})*{ease}':'{py}+({y - py})*{ease}',scale={out_w}:{out_h},setsar=1"
    return f"crop={w}:{h}:{x}:{y},scale={out_w}:{out_h},setsar=1"


TRANSITION = 0.3  # seconds a zoom or slide transition takes
POSITIONS = {
    "full": ("(W-w)/2", "(H-h)/2"),
    "center": ("(W-w)/2", "(H-h)/2"),
    "top": ("(W-w)/2", "H*0.14"),
    "bottom": ("(W-w)/2", "H*0.60"),
    "top_left": ("W*0.05", "H*0.14"),
    "top_right": ("W*0.95-w", "H*0.14"),
}


def overlay_filter(overlay: Overlay, media: str, out_w: int, out_h: int, fps: int) -> str:
    """Filters from an overlay's input to its picture: size, motion and fade-in."""
    duration = max(0.1, overlay.end - overlay.start)
    steps = [f"fps={fps}"] if media == "video" else []
    grow = []  # parts of a per-frame size factor
    if overlay.transition == "zoom":
        grow.append(f"0.15*max(0,1-t/{TRANSITION})")
    if overlay.motion == "kenburns" and media == "image":
        grow.append(f"0.08*t/{duration:.3f}")
    factor = "(1+" + "+".join(grow) + ")" if grow else None
    if overlay.style == "cutaway":
        steps.append(
            f"scale={out_w}:{out_h}:force_original_aspect_ratio=increase,"
            f"crop={out_w}:{out_h},setsar=1"
        )
        if factor:
            steps.append(
                f"scale=w='trunc({out_w}*{factor}/2)*2':h=-2:eval=frame,crop={out_w}:{out_h}"
            )
    else:
        width = even(out_w * (0.46 if overlay.style == "pip" else 0.84))
        steps.append(f"scale={width}:-2,setsar=1")
        if overlay.style == "pip":
            border = max(2, out_w // 135)
            steps.append(f"pad=iw+{2 * border}:ih+{2 * border}:{border}:{border}:color=white")
        if factor:
            steps.append(f"scale=w='trunc(iw*{factor}/2)*2':h=-2:eval=frame")
    steps.append("format=rgba")
    if overlay.transition != "cut":
        steps.append("fade=t=in:st=0:d=0.15:alpha=1")
    return ",".join(steps)


def overlay_position(overlay: Overlay) -> tuple[str, str]:
    x, y = POSITIONS["full" if overlay.style == "cutaway" else overlay.position]
    if overlay.transition == "slide" and overlay.style != "cutaway":
        # Slides in from the right edge over TRANSITION seconds.
        x = f"({x})+(W-({x}))*max(0,1-(t-{overlay.start:.3f})/{TRANSITION})"
    return x, y


TARGET_LUFS, TRUE_PEAK = -14.0, -1.5
MEASURE = f"loudnorm=I={TARGET_LUFS}:TP={TRUE_PEAK}:LRA=11:print_format=json"


@dataclass
class AudioPlan:
    """The audio beyond the speaker's own: a music bed, and the final loudness gain.

    `gain_db` comes from a quick audio-only measuring pass (`measure_command`) of the same
    mix; the render applies it with a peak limiter so the Short lands at -14 LUFS with
    peaks under -1.5 dBFS (the approach Story Mode's voiceovers use)."""

    music: str | None = None  # path of the track
    music_gain_db: float = 0.0  # puts the bed `under_voice_db` below the -14 LUFS speech
    voice_end: float = 0.0  # output second the last word ends (the bed swells after it)
    gain_db: float | None = None
    extra: dict = field(default_factory=dict)


def segment_inputs(edl: EDL, source: str) -> list[str]:
    fps, args = edl.canvas.fps, []
    for segment in edl.segments:
        pad = 2 / fps  # a little extra so the last frame exists after rounding
        args += [
            "-ss",
            f"{segment.start:.3f}",
            "-t",
            f"{segment.end - segment.start + pad:.3f}",
            "-i",
            source,
        ]
    return args


def audio_graph(
    edl: EDL, has_audio: bool, plan: AudioPlan | None, music_input: int | None, final: str
):
    """Filter lines from the segments' audio (plus music) to the label `final`."""
    from ..story.music import music_filter

    fade = edl.audio.edge_fade_ms / 1000
    lines, labels = [], []
    for index, segment in enumerate(edl.segments):
        duration = segment.end - segment.start
        if has_audio:
            audio = (
                f"[{index}:a:0]aresample=48000,aformat=channel_layouts=stereo,"
                f"atrim=0:{duration:.3f},asetpts=PTS-STARTPTS,"
            )
        else:  # a silent track of the same length keeps every player happy
            audio = f"anullsrc=r=48000:cl=stereo,atrim=0:{duration:.3f},asetpts=PTS-STARTPTS,"
        if fade > 0 and duration > 3 * fade:
            audio += f"afade=t=in:d={fade:.3f},afade=t=out:st={duration - fade:.3f}:d={fade:.3f},"
        lines.append(f"{audio}anull[a{index}]")
        labels.append(f"a{index}")
    lines.append("".join(f"[{a}]" for a in labels) + f"concat=n={len(labels)}:v=0:a=1[speech]")
    mixed = "speech"
    if plan and plan.music and music_input is not None:
        total = CutMap(edl.segments).duration
        lines.append(music_filter(music_input, plan.music_gain_db, plan.voice_end, total))
        lines.append("[speech][music]amix=inputs=2:normalize=0:duration=first[mixed]")
        mixed = "mixed"
    if plan and plan.gain_db is not None:
        ceiling = 10 ** ((TRUE_PEAK - 1.0) / 20)  # limiter sees samples, not true peaks
        lines.append(
            f"[{mixed}]volume={plan.gain_db:.2f}dB,"
            f"alimiter=limit={ceiling:.4f}:attack=5:release=50:level=false[{final}]"
        )
    else:
        lines.append(f"[{mixed}]anull[{final}]")
    return lines


def music_args(plan: AudioPlan | None, duration: float) -> list[str]:
    if not plan or not plan.music:
        return []
    return ["-stream_loop", "-1", "-t", f"{duration + 1:.3f}", "-i", plan.music]


def measure_command(edl: EDL, source: str, ffmpeg: str, has_audio: bool, plan: AudioPlan | None):
    """An audio-only pass over the same mix that reports its loudness (JSON on stderr)."""
    duration = CutMap(edl.segments).duration
    args = [ffmpeg, "-hide_banner", "-nostats", "-y", *segment_inputs(edl, source)]
    music = music_args(plan, duration)
    music_input = len(edl.segments) if music else None
    args += music
    lines = audio_graph(
        edl, has_audio, plan and AudioPlan(**{**plan.__dict__, "gain_db": None}), music_input, "pre"
    )
    lines.append(f"[pre]{MEASURE}[aout]")
    return args + ["-filter_complex", ";".join(lines), "-map", "[aout]", "-f", "null", "-"]


def frame_at(t: float, fps: int) -> int:
    return round(t * fps)


def build(
    edl: EDL,
    source: str,
    destination: str,
    quality: Quality,
    ffmpeg: str = "ffmpeg",
    ass_filter: str | None = None,
    has_audio: bool = True,
    assets: dict[str, tuple[str, str]] | None = None,
    plan: AudioPlan | None = None,
) -> list[str]:
    """The FFmpeg command for `edl` at `quality`. `assets` maps an overlay's asset id to
    (file path, "image" or "video"); overlays without a file are left out."""
    fps = edl.canvas.fps
    out_w, out_h = quality.width, quality.height
    cut_map = CutMap(edl.segments)
    args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *segment_inputs(edl, source)]
    graph, video_labels = [], []
    previous = None
    for index, segment in enumerate(edl.segments):
        out_start, out_end = cut_map.segment_output(segment.id)
        first_frame, last_frame = frame_at(out_start, fps), frame_at(out_end, fps)
        shots = [s for s in edl.shots if s.segment == segment.id] or [Shot(segment=segment.id)]
        if shots[0].at > 0:
            shots = [Shot(segment=segment.id, framing=shots[0].framing), *shots]
        bounds = [first_frame + frame_at(s.at, fps) for s in shots] + [last_frame]
        pieces = []
        for number, shot in enumerate(shots):
            a, b = bounds[number] - first_frame, min(bounds[number + 1], last_frame) - first_frame
            if b > a:
                pieces.append((number, shot, a, b))
        graph.append(
            f"[{index}:v:0]fps={fps},setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration=0.2,"
            f"split={len(pieces)}" + "".join(f"[s{index}p{n}]" for n, *_ in pieces)
        )
        for number, shot, a, b in pieces:
            label = f"v{index}_{number}"
            graph.append(
                f"[s{index}p{number}]trim=start_frame={a}:end_frame={b},setpts=PTS-STARTPTS,"
                f"{shot_filter(edl, shot, previous, out_w, out_h, label)}[{label}]"
            )
            video_labels.append(label)
            previous = shot
    graph.append(
        "".join(f"[{v}]" for v in video_labels) + f"concat=n={len(video_labels)}:v=1:a=0[vcat]"
    )
    # Overlays sit on the finished timeline (output seconds); the speaker's audio goes on.
    chain, next_input = "vcat", len(edl.segments)
    for number, overlay in enumerate(sorted(edl.overlays, key=lambda o: o.start)):
        path, media = (assets or {}).get(overlay.asset_id, (None, None))
        if path is None:
            continue
        duration = overlay.end - overlay.start
        if media == "image":
            args += ["-loop", "1", "-framerate", str(fps), "-t", f"{duration:.3f}", "-i", path]
        else:
            args += ["-stream_loop", "-1", "-t", f"{duration:.3f}", "-i", path]
        graph.append(
            f"[{next_input}:v:0]{overlay_filter(overlay, media, out_w, out_h, fps)},"
            f"setpts=PTS-STARTPTS+{overlay.start:.3f}/TB[ov{number}]"
        )
        x, y = overlay_position(overlay)
        graph.append(
            f"[{chain}][ov{number}]overlay=x='{x}':y='{y}':"
            f"enable='between(t,{overlay.start:.3f},{overlay.end:.3f})':eof_action=pass[b{number}]"
        )
        chain, next_input = f"b{number}", next_input + 1
    music = music_args(plan, cut_map.duration)
    args += music
    graph += audio_graph(edl, has_audio, plan, next_input if music else None, "aout")
    graph.append(f"[{chain}]{ass_filter or 'null'},format=yuv420p[vout]")
    args += [
        "-filter_complex", ";".join(graph),
        "-map", "[vout]", "-map", "[aout]",
        "-r", str(fps),
        "-c:v", "libx264", "-preset", quality.preset, "-crf", str(quality.crf),
        "-c:a", "aac", "-b:a", quality.audio_bitrate,
        "-movflags", "+faststart",
        "-t", f"{math.ceil(cut_map.duration * 1000) / 1000:.3f}",
        destination,
    ]  # fmt: skip
    return args
