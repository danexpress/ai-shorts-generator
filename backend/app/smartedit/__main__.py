"""Smart Edit one clip from the command line (no database, no web app):

    uv run python -m app.smartedit VIDEO --start 12 --end 45 [--out short.mp4]
        [--aggressiveness off|light|medium|high] [--style bold-karaoke] [--platform any]
        [--ai] [--preview] [--emoji]

It transcribes the range (Whisper), aligns words (WhisperX), labels speakers, tracks faces,
drafts the edit (rules by default; --ai uses SMARTEDIT_MODEL and needs ANTHROPIC_API_KEY),
plans shots, then renders with animated subtitles at -14 LUFS and prints the quality
checks. B-roll needs the app (its asset library and campaign rules).
"""

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ..config import Settings
from ..renderer import ffmpeg_path
from .compile import FINAL, PREVIEW
from .cutfinder import find_cuts
from .draft import rules_edl
from .edl import Context, CutMap, validate
from .faces import build_detector, track
from .quality import run_all
from .render import render_edl
from .shots import emphasis_guess, plan_shots
from .styles import styles
from .timing import build_aligner, build_embedder, clip_timing

SIZE = re.compile(r"Video: .*?(\d{2,5})x(\d{2,5})")
DURATION = re.compile(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)")


def probe(ffmpeg: str, path: Path) -> tuple[int, int, float]:
    log = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path)], capture_output=True, text=True, check=False
    ).stderr
    size, duration = SIZE.search(log), DURATION.search(log)
    if not size or not duration:
        raise SystemExit(f"{path} isn't a readable video.")
    h, m, s = duration.groups()
    return int(size.group(1)), int(size.group(2)), int(h) * 3600 + int(m) * 60 + float(s)


def transcribe(settings, ffmpeg: str, video: Path, start: float, end: float, folder: Path):
    """Whisper on just the range, as stored-transcript segments in source time."""
    from ..transcription.service import build_transcriber, to_segments

    audio = folder / "range.wav"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-y",
            "-ss",
            f"{start:.3f}",
            "-i",
            str(video),
            "-t",
            f"{end - start:.3f}",
        ]
        + ["-map", "0:a:0", "-ac", "1", "-ar", "16000", str(audio)],
        check=True,
    )
    result = build_transcriber(replace_align(settings)).transcribe(audio)
    segments = to_segments(result)
    for segment in segments:
        segment["start"] += start
        segment["end"] += start
        for word in segment["words"]:
            word["s"] = round(word["s"] + start, 3)
            word["e"] = round(word["e"] + start, 3)
    return segments, result.get("language") or "en"


def replace_align(settings):
    from dataclasses import replace

    return replace(settings, whisper_align="")  # Smart Edit aligns the range itself


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m app.smartedit", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument("video", type=Path)
    parser.add_argument("--start", type=float, required=True)
    parser.add_argument("--end", type=float, required=True)
    parser.add_argument("--out", type=Path, default=Path("smart-edit.mp4"))
    parser.add_argument(
        "--aggressiveness", default="medium", choices=["off", "light", "medium", "high"]
    )
    parser.add_argument("--style", default="bold-karaoke", choices=sorted(styles()))
    parser.add_argument("--platform", default="any", choices=["any", "shorts", "tiktok", "reels"])
    parser.add_argument(
        "--ai", action="store_true", help="let the AI draft pick the hook and emphasis"
    )
    parser.add_argument("--preview", action="store_true", help="480p preview instead of 1080x1920")
    parser.add_argument("--emoji", action="store_true", help="show the AI's emoji suggestions")
    args = parser.parse_args(argv)
    if args.end <= args.start:
        raise SystemExit("--end must be after --start.")

    settings = Settings()
    ffmpeg = ffmpeg_path(settings.ffmpeg_binary)
    width, height, duration = probe(ffmpeg, args.video)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="smartedit-") as folder:
        print(f"Transcribing {args.start:g}–{args.end:g} s…", flush=True)
        segments, language = transcribe(
            settings, ffmpeg, args.video, args.start, args.end, Path(folder)
        )
    print("Aligning words, labelling speakers and tracking faces…", flush=True)
    timing = clip_timing(
        settings, source=args.video, source_digest=None, revision=1, segments=segments, language=language,
        start=args.start, end=args.end, ffmpeg=ffmpeg,
        aligner=build_aligner(settings), embedder=build_embedder(settings),
    )  # fmt: skip
    detector = build_detector(settings)
    faces = None
    if detector is not None:
        faces = track(
            settings, source=args.video, source_digest=None, start=args.start, end=args.end,
            width=width, height=height, ffmpeg=ffmpeg, detector=detector,
        )  # fmt: skip
    meta = {
        "project_id": "cli",
        "duration": duration,
        "width": width,
        "height": height,
        "fps": None,
    }
    ctx = Context(source_duration=duration, words=timing.words, presets=set(styles()))
    result = None
    if args.ai:
        from ..llm_openai import build_llm
        from .llm_draft import draft_with_escalation

        models = [
            build_llm(settings, settings.smartedit_model, "low", "default", "Smart Edit", 8000),
            build_llm(
                settings,
                settings.smartedit_escalation_model,
                "medium",
                "default",
                "Smart Edit",
                8000,
            ),
        ]
        cuts = [
            c.public() for c in find_cuts(timing.words, args.start, args.end, args.aggressiveness)
        ]
        base = {"source": meta, "platform": args.platform}
        result, model, _ = draft_with_escalation(
            models, timing.words, cuts, ctx, base, args.aggressiveness
        )
        print(f"AI draft: {model}" if result else f"AI draft unusable ({model}); using jump cuts.")
    if result is None:
        result = validate(
            rules_edl(**meta, start=args.start, end=args.end, words=timing.words,
                      aggressiveness=args.aggressiveness, platform=args.platform),
            ctx,
        )  # fmt: skip
    if not result.ok:
        raise SystemExit("No usable edit: " + " ".join(result.errors))
    edl = result.edl
    edl.subtitles.preset, edl.subtitles.emoji_enabled = args.style, args.emoji
    edl.shots = plan_shots(
        edl, timing.words, faces, set(edl.subtitles.emphasis) or emphasis_guess(timing.words)
    )
    edl = validate(edl, ctx).edl or edl
    quality = PREVIEW if args.preview else FINAL
    print(f"Rendering {quality.width}x{quality.height}…", flush=True)
    seconds, snapshot = render_edl(
        settings, edl, timing.words, args.video, args.out, quality, faces=faces
    )
    checks = run_all(args.out, ffmpeg, edl, faces, {}, snapshot)
    cut_map = CutMap(edl.segments)
    summary = {
        "output": str(args.out),
        "seconds": round(cut_map.duration, 2),
        "source_seconds": round(args.end - args.start, 2),
        "cuts": len(edl.segments) - 1,
        "shots": len(edl.shots),
        "hook_first": edl.meta.montage,
        "timing": timing.public(),
        "people_on_camera": len((faces or {}).get("people") or []),
        "render_seconds": round(seconds, 1),
        "total_seconds": round(time.monotonic() - started, 1),
        "checks": {c["check"]: f"{c['status']}: {c['detail']}" for c in checks},
    }
    print(json.dumps(summary, indent=2))
    if any(c["status"] == "fail" for c in checks):
        sys.exit(2)


if __name__ == "__main__":
    main()
