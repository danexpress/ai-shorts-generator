"""Rule-based EDL drafts: the jump-cut edit for a clip at a chosen aggressiveness.

This is the starting point every Smart Edit gets once its words are timed. Later phases
let an LLM draft the EDL (hook, montage, shots, overlays); this draft is also what they
fall back to when the model's EDLs keep failing validation.
"""

from .cutfinder import find_cuts, keep_ranges
from .edl import EDL, Framing, Meta, Segment, Shot, Source, Subtitles

ORDER = ("high", "medium", "light", "off")


def rules_edl(
    *,
    project_id: str,
    duration: float,
    width: int | None,
    height: int | None,
    fps: float | None,
    start: float,
    end: float,
    words: list[dict],
    aggressiveness: str,
    platform: str = "any",
    preset: str = "clean-bold",
) -> EDL:
    cuts = find_cuts(words, start, end, aggressiveness)
    ranges = keep_ranges(start, end, cuts) or [(start, end)]
    segments = [Segment(id=f"s{i}", start=a, end=b) for i, (a, b) in enumerate(ranges, 1)]
    return EDL(
        source=Source(
            project_id=project_id, duration=duration, width=width, height=height, fps=fps
        ),
        segments=segments,
        shots=[Shot(segment=s.id, framing=Framing(target="center")) for s in segments],
        subtitles=Subtitles(preset=preset),
        meta=Meta(author="rules", aggressiveness=aggressiveness, platform=platform),
    )


def lighter(aggressiveness: str) -> str | None:
    """The next gentler level, used when a draft ends up shorter than the brief allows."""
    index = ORDER.index(aggressiveness) if aggressiveness in ORDER else len(ORDER) - 1
    return ORDER[index + 1] if index + 1 < len(ORDER) else None
