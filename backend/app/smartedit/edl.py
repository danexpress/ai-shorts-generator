"""The edit decision list (EDL): schema, cut map and validator.

Times:
- `segments[].start/end` are source seconds. Segments play in list order; their output
  times follow from that order (the cut map).
- `shots[].at` is seconds from the start of its segment.
- `overlays[].start/end` are output seconds (what the viewer sees).
- Word ids in `subtitles` refer to the edit's word list, which stays in source time;
  the cut map retimes words for the output, so subtitles survive any re-cut.

`validate()` returns a fixed copy plus what it changed, or the problems that make the
EDL unusable. Small problems are fixed (a cut through the middle of a word snaps to the
word's edge); structural ones are errors, fed back to the model that drafted the EDL or
shown to the creator who edited it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import pairwise
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = 1
MIN_SEGMENT = 0.2  # seconds; shorter pieces read as a glitch
MIN_OVERLAY = 0.5
MAX_LEAD_SILENCE = 0.5  # the first word must start this soon after the opening frame
LEAD_ROOM = 0.08  # breath kept before the first word when the opening is trimmed
HOOK_MAX = 3.0  # a montage opens with a hook of at most this long
EDGE_TOLERANCE = 0.25  # a segment this little outside the source is clamped, not rejected
EPSILON = 1e-3


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Source(Strict):
    project_id: str = Field(min_length=1, max_length=40)
    duration: float = Field(gt=0)
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)
    fps: float | None = Field(default=None, gt=0)


class Canvas(Strict):
    width: int = 1080
    height: int = 1920
    fps: int = Field(default=30, ge=15, le=60)


class Segment(Strict):
    id: str = Field(min_length=1, max_length=20)
    start: float = Field(ge=-EDGE_TOLERANCE)
    end: float
    role: Literal["hook", "body"] = "body"


class Framing(Strict):
    # center: the middle of the frame; face: the tracked face; speaker: the face of
    # `speaker` (diarization); split: two speakers stacked; manual: cx/cy as given.
    target: Literal["center", "face", "speaker", "split", "manual"] = "center"
    speaker: str | None = Field(default=None, max_length=8)
    zoom: float = Field(default=1.0, ge=1.0, le=1.6)
    cx: float = Field(default=0.5, ge=0.0, le=1.0)  # crop centre, fraction of source width
    cy: float = Field(default=0.5, ge=0.0, le=1.0)
    # split: the second speaker's crop centre (bottom half); cx/cy is the top half.
    cx2: float | None = Field(default=None, ge=0.0, le=1.0)
    cy2: float | None = Field(default=None, ge=0.0, le=1.0)
    # smooth: pan from the previous shot's position (same zoom) instead of cutting.
    ease: Literal["cut", "smooth"] = "cut"


class Shot(Strict):
    segment: str
    at: float = Field(default=0.0, ge=0.0)
    framing: Framing = Field(default_factory=Framing)


class Overlay(Strict):
    id: str = Field(min_length=1, max_length=20)
    asset_id: str = Field(min_length=1, max_length=40)
    style: Literal["cutaway", "pip", "product_card", "stat"] = "cutaway"
    start: float = Field(ge=0.0)
    end: float
    position: Literal["full", "top", "center", "bottom", "top_left", "top_right"] = "full"
    transition: Literal["cut", "zoom", "slide"] = "cut"
    motion: Literal["none", "kenburns"] = "none"
    label: str | None = Field(default=None, max_length=60)


class Subtitles(Strict):
    enabled: bool = True
    preset: str = Field(default="clean-bold", max_length=40)
    words_per_line: int = Field(default=3, ge=1, le=3)
    emphasis: list[str] = Field(default_factory=list, max_length=200)
    emoji_enabled: bool = False
    emoji: dict[str, str] = Field(default_factory=dict)
    placement: Literal["auto", "low", "middle", "high"] = "auto"


class Music(Strict):
    track: str = Field(min_length=1, max_length=200)
    under_voice_db: float = Field(default=18.0, ge=6.0, le=40.0)


class Audio(Strict):
    edge_fade_ms: int = Field(default=8, ge=0, le=50)
    music: Music | None = None
    target_lufs: float = Field(default=-14.0, ge=-24.0, le=-9.0)


class Meta(Strict):
    author: Literal["rules", "ai", "user"] = "rules"
    model: str | None = Field(default=None, max_length=80)
    aggressiveness: Literal["off", "light", "medium", "high"] = "medium"
    platform: Literal["any", "shorts", "tiktok", "reels"] = "any"
    montage: bool = False
    shot_seconds: float = Field(default=2.5, ge=1.0, le=10.0)  # average shot length target
    split_screen: bool = True  # stack both speakers when they trade lines quickly
    notes: str | None = Field(default=None, max_length=1000)


class EDL(Strict):
    schema_version: Literal[1] = SCHEMA_VERSION
    source: Source
    canvas: Canvas = Field(default_factory=Canvas)
    segments: list[Segment] = Field(min_length=1, max_length=300)
    shots: list[Shot] = Field(default_factory=list, max_length=600)
    overlays: list[Overlay] = Field(default_factory=list, max_length=40)
    subtitles: Subtitles = Field(default_factory=Subtitles)
    audio: Audio = Field(default_factory=Audio)
    meta: Meta = Field(default_factory=Meta)


# ---------- cut map ----------


class CutMap:
    """Source time <-> output time for an EDL's segments (played in list order)."""

    def __init__(self, segments):
        self.pieces = []  # (segment id, source start, source end, output start)
        cursor = 0.0
        for segment in segments:
            self.pieces.append((segment.id, segment.start, segment.end, cursor))
            cursor += segment.end - segment.start
        self.duration = round(cursor, 3)

    def to_output(self, t: float) -> float | None:
        """Output time of source time `t`, or None when that moment was cut."""
        for _id, start, end, out in self.pieces:
            if start - EPSILON <= t <= end + EPSILON:
                return round(out + min(max(t, start), end) - start, 3)
        return None

    def to_source(self, t: float) -> tuple[str, float]:
        """(segment id, source time) shown at output time `t`."""
        for seg_id, start, end, out in self.pieces:
            if t < out + (end - start) - EPSILON or seg_id == self.pieces[-1][0]:
                return seg_id, round(start + max(0.0, t - out), 3)
        raise ValueError("Empty cut map.")

    def segment_output(self, segment_id: str) -> tuple[float, float]:
        for seg_id, start, end, out in self.pieces:
            if seg_id == segment_id:
                return out, round(out + end - start, 3)
        raise KeyError(segment_id)

    def words(self, words: list[dict]) -> list[dict]:
        """The words still heard after the cuts, with output times, in output order.

        A word is kept when its midpoint survives; a word cut through at a segment edge
        is clamped to the segment (it is partly audible).
        """
        result = []
        for _id, start, end, out in self.pieces:
            for word in words:
                middle = (word["start"] + word["end"]) / 2
                if start - EPSILON <= middle <= end + EPSILON:
                    s, e = max(word["start"], start), min(word["end"], end)
                    result.append(
                        {
                            **word,
                            "start": round(out + s - start, 3),
                            "end": round(out + e - start, 3),
                        }
                    )
        return result

    def cuts(self) -> list[float]:
        """Output times where one segment ends and the next begins."""
        return [round(out, 3) for _id, _s, _e, out in self.pieces[1:]]


# ---------- validation ----------


@dataclass(frozen=True)
class EditRules:
    """What a campaign brief allows (everything, unless the brief bans it)."""

    allow_broll: bool = True
    allow_stock: bool = True
    allow_ai_images: bool = True
    allow_edits: bool = True
    allow_music: bool = True


@dataclass
class Context:
    source_duration: float
    words: list[dict] = field(default_factory=list)  # source-time words with ids
    # asset id -> {"kind": campaign|stock|ai|graphic, "licence", "campaign_id"}
    assets: dict[str, dict] = field(default_factory=dict)
    campaign_id: str | None = None  # the campaign this clip belongs to
    rules: EditRules = field(default_factory=EditRules)
    min_seconds: float | None = None
    max_seconds: float | None = None
    presets: set[str] | None = None
    music_tracks: set[str] | None = None
    speakers: set[str] | None = None
    max_overlays: int = 8


@dataclass
class Result:
    edl: EDL | None
    fixes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.edl is not None and not self.errors


def fmt(t: float) -> str:
    return f"{t:.2f} s"


def snap_to_words(t: float, words: list[dict], prefer: str) -> float:
    """Move a cut that falls inside a word to that word's nearer edge (`prefer` breaks ties:
    "start" for a segment start, "end" for a segment end)."""
    for word in words:
        if word["start"] + EPSILON < t < word["end"] - EPSILON:
            to_start, to_end = t - word["start"], word["end"] - t
            if to_start < to_end or (to_start == to_end and prefer == "start"):
                return word["start"]
            return word["end"]
    return t


def validate(edl: EDL, ctx: Context) -> Result:
    edl = edl.model_copy(deep=True)
    result = Result(edl)
    fixes, errors = result.fixes, result.errors
    duration = ctx.source_duration

    # Segments: inside the source, cut between words, long enough, no footage twice.
    ids = [s.id for s in edl.segments]
    if len(set(ids)) != len(ids):
        errors.append("Segment ids must be unique.")
    for segment in edl.segments:
        if segment.start < -EPSILON or segment.end > duration + EPSILON:
            if segment.start < -EDGE_TOLERANCE or segment.end > duration + EDGE_TOLERANCE:
                errors.append(
                    f"Segment {segment.id} ({fmt(segment.start)}–{fmt(segment.end)}) is outside "
                    f"the source (0–{fmt(duration)})."
                )
                continue
            segment.start, segment.end = max(0.0, segment.start), min(duration, segment.end)
            fixes.append(f"Segment {segment.id} was trimmed to the source.")
        start = snap_to_words(segment.start, ctx.words, "start")
        end = snap_to_words(segment.end, ctx.words, "end")
        if (start, end) != (segment.start, segment.end):
            fixes.append(f"Segment {segment.id} now cuts between words, not through one.")
            segment.start, segment.end = start, end
        segment.start, segment.end = round(segment.start, 3), round(segment.end, 3)
        if segment.end - segment.start < MIN_SEGMENT - EPSILON:
            errors.append(
                f"Segment {segment.id} is {fmt(max(0.0, segment.end - segment.start))} long; "
                f"segments need at least {fmt(MIN_SEGMENT)}."
            )
    ordered = sorted(edl.segments, key=lambda s: s.start)
    for a, b in pairwise(ordered):
        if b.start < a.end - EPSILON:
            errors.append(f"Segments {a.id} and {b.id} use the same footage twice.")
    if not edl.meta.montage and [s.id for s in ordered] != ids:
        errors.append(
            "Segments must stay in source order unless montage mode is on "
            "(montage lets a stronger hook from later open the clip)."
        )
    if edl.meta.montage:
        hook = edl.segments[0]
        if hook.role != "hook":
            errors.append("In montage mode the first segment must be the hook.")
        elif hook.end - hook.start > HOOK_MAX + EPSILON:
            errors.append(f"The hook segment must be at most {fmt(HOOK_MAX)}.")
    for segment in edl.segments[1:]:
        if segment.role == "hook":
            errors.append(f"Only the first segment can be the hook ({segment.id} isn't first).")
    if errors:
        return Result(None, fixes, errors)

    # The opening frame must have speech almost at once: trim dead air before the hook.
    first = edl.segments[0]
    spoken = [w for w in ctx.words if first.start - EPSILON <= w["start"] < first.end]
    if spoken and spoken[0]["start"] - first.start > MAX_LEAD_SILENCE:
        new_start = round(spoken[0]["start"] - LEAD_ROOM, 3)
        if first.end - new_start >= MIN_SEGMENT:
            fixes.append(
                f"Trimmed {fmt(new_start - first.start)} of silence before the first word."
            )
            first.start = new_start

    cut_map = CutMap(edl.segments)
    total = cut_map.duration
    if ctx.min_seconds is not None and total < ctx.min_seconds - EPSILON:
        errors.append(f"The edit is {fmt(total)}; it must be at least {fmt(ctx.min_seconds)}.")
    if ctx.max_seconds is not None and total > ctx.max_seconds + EPSILON:
        errors.append(f"The edit is {fmt(total)}; it must be at most {fmt(ctx.max_seconds)}.")

    # Shots: on a real segment, inside it, framing inside the source frame.
    lengths = {s.id: s.end - s.start for s in edl.segments}
    shots = []
    for shot in edl.shots:
        if shot.segment not in lengths:
            errors.append(f"A shot refers to segment {shot.segment!r}, which doesn't exist.")
            continue
        if shot.at >= lengths[shot.segment] - EPSILON:
            if shot.at > 0:
                fixes.append(f"Dropped a shot starting after segment {shot.segment} ends.")
            continue
        framing = shot.framing
        if framing.target == "speaker":
            if not framing.speaker:
                errors.append(f"A shot in segment {shot.segment} targets a speaker but names none.")
            elif ctx.speakers is not None and framing.speaker not in ctx.speakers:
                errors.append(f"Speaker {framing.speaker!r} doesn't speak in this clip.")
        if framing.target == "split" and (framing.cx2 is None or framing.cy2 is None):
            errors.append(f"A split shot in segment {shot.segment} needs both speakers' positions.")
        half_w, half_h = crop_half_size(edl, framing.zoom, split=framing.target == "split")
        cx = min(max(framing.cx, half_w), 1 - half_w)
        cy = min(max(framing.cy, half_h), 1 - half_h)
        moved = (round(cx, 4), round(cy, 4)) != (round(framing.cx, 4), round(framing.cy, 4))
        framing.cx, framing.cy = round(cx, 4), round(cy, 4)
        if framing.cx2 is not None and framing.cy2 is not None:
            cx2 = min(max(framing.cx2, half_w), 1 - half_w)
            cy2 = min(max(framing.cy2, half_h), 1 - half_h)
            moved |= (round(cx2, 4), round(cy2, 4)) != (
                round(framing.cx2, 4),
                round(framing.cy2, 4),
            )
            framing.cx2, framing.cy2 = round(cx2, 4), round(cy2, 4)
        if moved:
            fixes.append(f"A shot in segment {shot.segment} was moved to stay inside the frame.")
        shots.append(shot)
    order = {s.id: i for i, s in enumerate(edl.segments)}
    edl.shots = sorted(shots, key=lambda s: (order[s.segment], s.at))

    # Overlays: inside the output, a recorded licence, no two in the same place at once.
    overlays = []
    for overlay in edl.overlays:
        asset = ctx.assets.get(overlay.asset_id)
        if asset is None:
            fixes.append(f"Removed overlay {overlay.id}: its asset no longer exists.")
            continue
        owner = asset.get("campaign_id")
        if asset.get("kind") == "campaign" and owner and owner != ctx.campaign_id:
            errors.append(
                f"Overlay {overlay.id} uses another campaign's asset; "
                "a campaign's assets can only be used in its own clips."
            )
            continue
        if not asset.get("licence"):
            errors.append(
                f"Overlay {overlay.id} uses an asset with no recorded licence; "
                "every B-roll asset needs one."
            )
            continue
        if overlay.start >= total - EPSILON:
            fixes.append(f"Removed overlay {overlay.id}: it starts after the edit ends.")
            continue
        if overlay.end > total + EPSILON:
            overlay.end = total
            fixes.append(f"Overlay {overlay.id} now ends with the edit.")
        if overlay.end - overlay.start < MIN_OVERLAY - EPSILON:
            errors.append(f"Overlay {overlay.id} must last at least {fmt(MIN_OVERLAY)}.")
            continue
        overlays.append(overlay)
    overlays.sort(key=lambda o: o.start)
    for i, a in enumerate(overlays):
        for b in overlays[i + 1 :]:
            if b.start >= a.end - EPSILON:
                break
            if a.style == "cutaway" and b.style == "cutaway":
                errors.append(f"Full-frame cutaways {a.id} and {b.id} overlap.")
            elif a.position == b.position:
                errors.append(f"Overlays {a.id} and {b.id} cover the same spot at the same time.")
    if len(overlays) > ctx.max_overlays:
        errors.append(f"At most {ctx.max_overlays} overlays per clip ({len(overlays)} given).")
    edl.overlays = overlays

    # Subtitles: a known style; emphasis and emoji only on words of this edit.
    if ctx.presets is not None and edl.subtitles.preset not in ctx.presets:
        errors.append(f"Unknown subtitle style {edl.subtitles.preset!r}.")
    word_ids = {w["id"] for w in ctx.words}
    emphasis = [i for i in edl.subtitles.emphasis if i in word_ids]
    emoji = {i: e for i, e in edl.subtitles.emoji.items() if i in word_ids and 0 < len(e) <= 8}
    if emphasis != edl.subtitles.emphasis or emoji != edl.subtitles.emoji:
        fixes.append("Dropped subtitle emphasis or emoji on words that aren't in this edit.")
        edl.subtitles.emphasis, edl.subtitles.emoji = emphasis, emoji

    music = edl.audio.music
    if music and ctx.music_tracks is not None and music.track not in ctx.music_tracks:
        errors.append(f"Music track {music.track!r} isn't in the music library.")

    errors += rule_violations(edl, ctx)
    return Result(None if errors else edl, fixes, errors)


def crop_half_size(edl: EDL, zoom: float, split: bool = False) -> tuple[float, float]:
    """Half the crop window, as fractions of the source frame, for a 9:16 fill at `zoom`
    (or for one half of a split screen, 9:8)."""
    width, height = edl.source.width, edl.source.height
    if not width or not height:
        return 0.5 / zoom, 0.5 / zoom
    target = edl.canvas.width / (edl.canvas.height / 2 if split else edl.canvas.height)
    if width / height > target:  # wider source: full height, a slice of the width
        crop_w, crop_h = height * target / width, 1.0
    else:
        crop_w, crop_h = 1.0, width / target / height
    return crop_w / zoom / 2, crop_h / zoom / 2


def overlay_kinds(edl: EDL, ctx: Context) -> set[str]:
    return {ctx.assets[o.asset_id]["kind"] for o in edl.overlays if o.asset_id in ctx.assets}


def rule_violations(edl: EDL, ctx: Context) -> list[str]:
    """What the campaign brief bans that this EDL contains (blocks the render)."""
    rules, problems = ctx.rules, []
    if not rules.allow_edits:
        if len(edl.segments) > 1 or edl.meta.montage:
            problems.append("The brief bans edits: keep the clip as one continuous stretch.")
        if any(s.framing.zoom > 1.0 + EPSILON for s in edl.shots):
            problems.append("The brief bans edits: remove the punch-in zooms.")
    if edl.overlays and not rules.allow_broll:
        problems.append("The brief bans B-roll and overlays.")
    else:
        kinds = overlay_kinds(edl, ctx)
        if "stock" in kinds and not rules.allow_stock:
            problems.append("The brief bans stock footage.")
        if "ai" in kinds and not rules.allow_ai_images:
            problems.append("The brief bans AI-generated imagery.")
    if edl.audio.music and not rules.allow_music:
        problems.append("The brief bans added music.")
    return problems
