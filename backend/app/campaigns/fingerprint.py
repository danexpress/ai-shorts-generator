"""Perceptual fingerprints of rendered clips and the near-duplicate test.

Each second of a render is shrunk to a 9×8 grayscale image and turned into a 64-bit
difference hash (dHash): bit = "this pixel is brighter than its right neighbour".
Re-encoding, small brightness changes and resolution changes barely move it, so two
renders of the same moment match even when they are different files.

Two clips are near-identical when either:
- they cut overlapping ranges of the same source (≥ OVERLAP of the shorter clip), which
  catches re-crops, re-captions and slight trims of the same moment; or
- their per-second hashes match (Hamming distance ≤ MAX_DISTANCE) on ≥ FRAME_SHARE of
  the shorter clip's seconds, at some offset within ±MAX_OFFSET seconds, which catches
  the same footage uploaded twice.
"""

import subprocess
from pathlib import Path

OVERLAP = 0.8
MAX_DISTANCE = 10
FRAME_SHARE = 0.9
MAX_OFFSET = 2
MIN_FRAMES = 3  # too few seconds to judge by pixels; the range rule still applies
MAX_FRAMES = 600


def dhash(pixels: bytes) -> str:
    """64-bit difference hash of one 9×8 grayscale frame, as 16 hex digits."""
    bits = 0
    for row in range(8):
        for col in range(8):
            left, right = pixels[row * 9 + col], pixels[row * 9 + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return f"{bits:016x}"


def frame_hashes(path: Path, ffmpeg: str) -> list[str]:
    """One hash per second of the video (empty when it can't be decoded)."""
    try:
        result = subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-i",
                str(path),
                "-vf",
                "fps=1,scale=9:8:flags=area,format=gray",
            ]
            + ["-frames:v", str(MAX_FRAMES), "-f", "rawvideo", "-"],
            capture_output=True,
            timeout=300,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    data = result.stdout if result.returncode == 0 else b""
    return [dhash(data[i : i + 72]) for i in range(0, len(data) - 71, 72)]


def hamming(a: str, b: str) -> int:
    return (int(a, 16) ^ int(b, 16)).bit_count()


def frames_match(a: list[str], b: list[str]) -> bool:
    shorter = min(len(a), len(b))
    if shorter < MIN_FRAMES:
        return False
    for offset in range(-MAX_OFFSET, MAX_OFFSET + 1):
        pairs = [(a[i], b[i + offset]) for i in range(len(a)) if 0 <= i + offset < len(b)]
        matched = sum(1 for x, y in pairs if hamming(x, y) <= MAX_DISTANCE)
        if matched >= FRAME_SHARE * shorter:
            return True
    return False


def ranges_of(record) -> list[tuple[float, float]]:
    """The source stretches a render shows (a Smart Edit can use several)."""
    ranges = getattr(record, "source_ranges", None)
    if ranges:
        return [(float(a), float(b)) for a, b in ranges]
    return [(record.source_start, record.source_end)]


def ranges_overlap(a, b) -> bool:
    """Same footage: the shared seconds are at least OVERLAP of the shorter render's."""
    if a.project_id != b.project_id:
        return False
    mine, theirs = ranges_of(a), ranges_of(b)
    overlap = sum(
        max(0.0, min(x_end, y_end) - max(x_start, y_start))
        for x_start, x_end in mine
        for y_start, y_end in theirs
    )
    shorter = min(sum(e - s for s, e in mine), sum(e - s for s, e in theirs))
    return shorter > 0 and overlap >= OVERLAP * shorter


def near_duplicate(a, b) -> bool:
    """`a` and `b` are ClipFingerprintRecords (or anything with the same fields)."""
    return ranges_overlap(a, b) or frames_match(a.hashes or [], b.hashes or [])
