"""Variants of an approved moment: different hook line, caption style, length and opening.

They all cut the same stretch of the source, so fingerprinting groups them as one clip:
the review picks the best one and only that one can be scheduled. They are alternatives
to choose from, not copies to post separately.
"""

from ..captions.presets import PRESETS
from ..highlights.transcript import words_of

OPENINGS = (0.0, 0.6, 1.2)  # seconds into the moment the clip may start
LENGTHS = (1.0, 0.9, 0.82)  # share of the moment's length kept


def plan_variants(moment, segments, low, high, count, presets=None) -> list[dict]:
    presets = list(presets or PRESETS)
    words = [w for w in words_of(segments) if moment.start - 0.01 <= w["start"] < moment.end]
    hooks = moment.hooks or [moment.hook]
    planned, seen = [], set()
    for number in range(count):
        opening, share = OPENINGS[number % len(OPENINGS)], LENGTHS[number % len(LENGTHS)]
        start = next(
            (w["start"] for w in words if w["start"] >= moment.start + opening), moment.start
        )
        if moment.end - start < low:
            start = moment.start
        target = start + (moment.end - moment.start) * share
        end = max((w["end"] for w in words if w["end"] <= target), default=moment.end)
        if end - start < low:
            end = moment.end
        end = min(end, start + high)
        variant = {
            "number": number + 1,
            "hook_text": hooks[number % len(hooks)],
            "caption_preset": presets[number % len(presets)],
            "start": round(start, 3),
            "end": round(end, 3),
            "opening_offset": round(start - moment.start, 3),
        }
        key = (variant["hook_text"], variant["caption_preset"], variant["start"], variant["end"])
        if key not in seen:
            seen.add(key)
            planned.append(variant)
    return planned
