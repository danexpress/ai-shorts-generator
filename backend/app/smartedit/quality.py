"""Quality checks for a Smart Edit render (run by Clip Factory QA and after final renders).

Each check returns {"check", "status": pass | fail, "detail", "fix": None}:
- black_frames: no black frame anywhere (cuts and overlays must never flash black);
- face_cover: no inset overlay (picture-in-picture, card) covers the speaker's face for
  more than 1 s; a full cutaway is allowed, since it replaces the picture on purpose;
- subtitle_contrast: subtitles stand out from what is actually behind them in the
  rendered frames (3:1, the WCAG level for large text), unless the style's own box or
  thick outline gives them a solid backing;
- clipping: no audio samples at full scale.
"""

import io
import re
import subprocess
from pathlib import Path

from . import layout
from .edl import EDL
from .styles import get_style

MAX_COVER = 1.0  # seconds an inset may cover a face
MIN_CONTRAST = 3.0
SAMPLE_FPS = 5  # face samples per second (faces.SAMPLE_FPS)
BLACK = re.compile(r"black_start:([\d.]+) black_end:([\d.]+)")
MAX_VOLUME = re.compile(r"max_volume: (-?[\d.]+) dB")
AT_ZERO = re.compile(r"histogram_0db: (\d+)")


def result(name, ok, detail) -> dict:
    return {"check": name, "status": "pass" if ok else "fail", "detail": detail, "fix": None}


def ffmpeg_log(ffmpeg: str, args: list[str]) -> str:
    completed = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostats", *args, "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    return completed.stderr


def black_frames(path: Path, ffmpeg: str) -> dict:
    log = ffmpeg_log(
        ffmpeg, ["-i", str(path), "-vf", "blackdetect=d=0.03:pic_th=0.98:pix_th=0.08", "-an"]
    )
    spans = [(float(a), float(b)) for a, b in BLACK.findall(log)]
    if not spans:
        return result("black_frames", True, "No black frames.")
    where = ", ".join(f"{a:.2f}–{b:.2f} s" for a, b in spans[:5])
    return result("black_frames", False, f"Black frames at {where}.")


def face_cover(edl: EDL, faces: dict | None, sizes: dict) -> dict:
    """Seconds each inset overlay sits over a tracked face (face samples are 0.2 s apart)."""
    samples = (faces or {}).get("samples") or []
    worst, culprit = 0.0, None
    for overlay in edl.overlays:
        if overlay.style == "cutaway":
            continue
        alone = edl.model_copy(update={"overlays": [overlay]})
        (inset,) = layout.overlay_rects(alone, sizes, overlay.start, overlay.end) or (None,)
        if inset is None:
            continue
        covered = sum(
            1
            for sample in samples
            if any(
                face.hits(inset)
                for face in layout.face_rects(
                    edl, {"samples": [sample]}, overlay.start, overlay.end
                )
            )
        )
        seconds = covered / SAMPLE_FPS
        if seconds > worst:
            worst, culprit = seconds, overlay.id
    if worst > MAX_COVER:
        return result(
            "face_cover",
            False,
            f"Overlay {culprit} covers the speaker's face for {worst:.1f} s (at most {MAX_COVER:g} s).",
        )
    return result("face_cover", True, "No inset covers a face for more than 1 s.")


def luminance(rgb) -> float:
    def channel(c):
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(a, b) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def hex_rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def frame_at(path: Path, ffmpeg: str, t: float):
    from PIL import Image

    data = subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-ss",
            f"{t:.3f}",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "-",
        ],
        capture_output=True,
        timeout=120,
        check=False,
    ).stdout
    return Image.open(io.BytesIO(data)).convert("RGB") if data else None


def subtitle_contrast(path: Path, ffmpeg: str, snapshot: dict | None, preset: str) -> dict:
    """Text colour against the picture right around each caption line (the strips just
    above and below it, where the same picture continues behind the words)."""
    import numpy as np

    placements = (snapshot or {}).get("placement") or []
    if not placements:
        return result("subtitle_contrast", True, "No subtitles to check.")
    style = get_style(preset)
    if style.box is not None and style.box.opacity >= 0.6:
        return result(
            "subtitle_contrast", True, f"{style.label} draws a solid box behind the text."
        )
    text = hex_rgb(style.text_color)
    backed = style.outline >= 6 and contrast(text, hex_rgb(style.outline_color)) >= 4.5
    worst, when = None, None
    step = max(1, len(placements) // 6)
    for place in placements[::step][:6]:
        frame = frame_at(path, ffmpeg, (place["start"] + place["end"]) / 2)
        if frame is None:
            continue
        pixels = np.asarray(frame)
        scale = frame.height / layout.CANVAS[1]
        half = style.font_size * 0.75 * scale
        y = place["y"] * scale
        above = pixels[max(0, int(y - 2.2 * half)) : max(0, int(y - 1.4 * half))]
        below = pixels[int(y + 1.4 * half) : int(y + 2.2 * half)]
        around = np.concatenate([above.reshape(-1, 3), below.reshape(-1, 3)])
        if not len(around):
            continue
        background = tuple(np.median(around, axis=0))
        ratio = contrast(text, background)
        if worst is None or ratio < worst:
            worst, when = ratio, place["start"]
    if worst is None or worst >= MIN_CONTRAST:
        detail = (
            "No frame to check."
            if worst is None
            else f"Subtitles stand out from the picture (lowest {worst:.1f}:1)."
        )
        return result("subtitle_contrast", True, detail)
    if backed:
        return result(
            "subtitle_contrast",
            True,
            f"The picture is close to the text colour at {when:.1f} s ({worst:.1f}:1), but the thick outline keeps it readable.",
        )
    return result(
        "subtitle_contrast",
        False,
        f"At {when:.1f} s the subtitles contrast only {worst:.1f}:1 with the picture behind them "
        f"(needs {MIN_CONTRAST:g}:1). Pick a boxed or thick-outline style.",
    )


def clipping(path: Path, ffmpeg: str) -> dict:
    log = ffmpeg_log(ffmpeg, ["-i", str(path), "-vn", "-af", "volumedetect"])
    peak = MAX_VOLUME.search(log)
    at_zero = AT_ZERO.search(log)
    if peak is None:
        return result("clipping", True, "No audio to check.")
    level = float(peak.group(1))
    clipped = int(at_zero.group(1)) if at_zero else 0
    if level >= -0.1 and clipped > 10:
        return result("clipping", False, f"{clipped} audio samples hit full scale (clipping).")
    return result("clipping", True, f"Peak {level:.1f} dBFS, no clipping.")


def run_all(path: Path, ffmpeg: str, edl: EDL, faces, sizes, snapshot) -> list[dict]:
    return [
        black_frames(path, ffmpeg),
        face_cover(edl, faces, sizes),
        subtitle_contrast(path, ffmpeg, snapshot, edl.subtitles.preset),
        clipping(path, ffmpeg),
    ]
