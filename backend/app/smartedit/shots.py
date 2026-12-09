"""Shot planning: framing, punch-ins and speaker switching for an EDL's segments.

From one camera, variety comes from:
- reframing on the speaker's face (9:16 crop that follows them; small moves are ignored
  inside a dead zone and larger ones pan smoothly instead of jumping);
- punch-ins (100% -> 115%) on emphasis words, and whenever a shot has run longer than
  the platform's pacing target, so the frame changes regularly;
- a cut at every jump cut, alternating zoom so jump cuts read as intentional;
- with two diarized speakers on camera: framing the one talking, and a split screen
  (one above the other) when they trade lines quickly.
"""

from itertools import pairwise

from .edl import EDL, Framing, Shot

PACING = {"any": 2.5, "shorts": 2.6, "tiktok": 2.0, "reels": 2.3}  # average shot seconds
PUNCH_ZOOM = 1.15
MIN_SHOT = 0.8  # seconds; never cut sooner than this after the previous shot
DEAD_ZONE = 0.05  # face moves smaller than this (fraction of width) don't reframe
QUICK_TURN = 1.5  # turns shorter than this, back and forth, mean both are talking
SPLIT_MIN = 2.5  # seconds of quick back-and-forth before a split screen is used
MOTION_MARGIN = 0.01  # how much more the speaker's mouth must move than the others'


def mapping(words: list[dict], samples: list[dict], people: list[dict]) -> dict[str, int]:
    """Speaker label -> person id: the face whose mouth moves most while that speaker talks.

    Falls back to left-to-right order of first appearance when motion can't tell."""
    speakers = sorted({w["speaker"] for w in words if w.get("speaker")})
    if not speakers or not people:
        return {}
    scores: dict[tuple[str, int], list[float]] = {}
    for word in words:
        speaker = word.get("speaker")
        if not speaker:
            continue
        for sample in samples:
            if word["start"] - 0.1 <= sample["t"] <= word["end"] + 0.1:
                for face in sample["faces"]:
                    if face.get("motion") is not None and "person" in face:
                        scores.setdefault((speaker, face["person"]), []).append(face["motion"])
    average = {k: sum(v) / len(v) for k, v in scores.items() if v}
    # Evidence only counts when one face clearly moves more than the others while that
    # speaker talks (a still image, or everyone moving alike, tells nothing).
    for speaker in speakers:
        mine = sorted((v for (s, _p), v in average.items() if s == speaker), reverse=True)
        if len(mine) < 2 or mine[0] - mine[1] < MOTION_MARGIN:
            average = {k: v for k, v in average.items() if k[0] != speaker}
    result, used = {}, set()
    pairs = sorted(average.items(), key=lambda kv: -kv[1])
    for (speaker, person), _ in pairs:
        if speaker not in result and person not in used:
            result[speaker] = person
            used.add(person)
    for speaker in speakers:  # no motion evidence: next unused person, left to right
        if speaker not in result:
            free = [p["id"] for p in people if p["id"] not in used]
            if free:
                result[speaker] = free[0]
                used.add(free[0])
    return result


def face_position(samples, person, t) -> tuple[float, float] | None:
    """Where `person` (or, with None, the largest face) is near time t (±0.4 s average)."""
    near = [s for s in samples if abs(s["t"] - t) <= 0.4]
    points = []
    for sample in near:
        faces = [f for f in sample["faces"] if person is None or f.get("person") == person]
        if faces:
            face = max(faces, key=lambda f: f["w"])
            points.append((face["cx"], face["cy"]))
    if not points:
        return None
    return sum(p[0] for p in points) / len(points), sum(p[1] for p in points) / len(points)


def primary_person(people: list[dict]) -> int | None:
    return max(people, key=lambda p: p["presence"])["id"] if people else None


def speaker_at(words, t) -> str | None:
    for word in words:
        if word["start"] - 0.05 <= t <= word["end"] + 0.05:
            return word.get("speaker")
    before = [w for w in words if w["end"] <= t]
    return before[-1].get("speaker") if before else None


def turns(words: list[dict], start: float, end: float) -> list[tuple[float, float, str]]:
    """(start, end, speaker) runs of one speaker inside [start, end]."""
    runs = []
    for word in words:
        if word["end"] <= start or word["start"] >= end or not word.get("speaker"):
            continue
        if runs and runs[-1][2] == word["speaker"]:
            runs[-1][1] = word["end"]
        else:
            runs.append([max(start, word["start"]), word["end"], word["speaker"]])
    return [(a, min(b, end), s) for a, b, s in runs]


def quick_exchanges(runs) -> list[tuple[float, float]]:
    """Stretches where speakers alternate in short turns for at least SPLIT_MIN seconds."""
    spans, current = [], None
    for a, b, _ in runs:
        if b - a < QUICK_TURN:
            current = [a, b] if current is None else [current[0], b]
        else:
            if current and current[1] - current[0] >= SPLIT_MIN:
                spans.append(tuple(current))
            current = None
    if current and current[1] - current[0] >= SPLIT_MIN:
        spans.append(tuple(current))
    return spans


def plan_shots(
    edl: EDL,
    words: list[dict],
    faces: dict | None,
    emphasis: set[str] | None = None,
) -> list[Shot]:
    """Shots for every segment of `edl` (source-time words with speakers and ids)."""
    samples = (faces or {}).get("samples") or []
    people = (faces or {}).get("people") or []
    speakers = mapping(words, samples, people) if len(people) >= 2 else {}
    multi = len(set(speakers.values())) >= 2
    main = primary_person(people)
    pace = edl.meta.shot_seconds or PACING.get(edl.meta.platform, 2.5)
    emphasis = emphasis or set()
    shots, zoom_in = [], False

    for segment in edl.segments:
        seg_words = [w for w in words if segment.start <= w["start"] < segment.end]
        runs = turns(words, segment.start, segment.end) if multi else []
        splits = quick_exchanges(runs) if edl.meta.split_screen and multi else []
        # Candidate cut points (source time): speaker changes, emphasis words, then pacing.
        points = {segment.start}
        for a, _b, _s in runs[1:]:
            points.add(a)
        for a, b in splits:
            points.update({a, b})
        for word in seg_words:
            if word["id"] in emphasis:
                points.add(word["start"])
        ordered = sorted(p for p in points if segment.start <= p < segment.end - 0.5)
        filled, last = [], None
        for point in ordered:
            if last is not None and point - last < MIN_SHOT:
                continue
            filled.append(point)
            last = point
        # Pacing: add a cut at the next word start whenever a shot runs past 1.5x the target.
        paced = []
        boundaries = filled + [segment.end]
        for a, b in pairwise(boundaries):
            paced.append(a)
            cursor = a
            while b - cursor > pace * 1.5:
                target = cursor + pace
                nxt = next(
                    (w["start"] for w in seg_words if target <= w["start"] < b - MIN_SHOT), None
                )
                if nxt is None:
                    break
                paced.append(nxt)
                cursor = nxt
        previous = None
        for point in paced:
            in_split = next(((a, b) for a, b in splits if a <= point < b), None)
            framing = Framing(target="center")
            if in_split and multi:
                ids = sorted(set(speakers.values()))[:2]
                top = face_position(samples, ids[0], point) or (0.5, 0.5)
                bottom = face_position(samples, ids[1], point) or (0.5, 0.5)
                framing = Framing(
                    target="split", cx=top[0], cy=top[1], cx2=bottom[0], cy2=bottom[1]
                )
            else:
                speaker = speaker_at(words, point) if multi else None
                person = speakers.get(speaker) if speaker else main
                where = face_position(samples, person, point) if samples else None
                if where:
                    framing = (
                        Framing(target="speaker", speaker=speaker, cx=where[0], cy=where[1])
                        if speaker
                        else Framing(target="face", cx=where[0], cy=where[1])
                    )
            if framing.target != "split":
                same_subject = (
                    previous is not None
                    and previous.framing.target == framing.target
                    and (previous.framing.speaker == framing.speaker)
                )
                # Same person within one take, small move: keep the framing still.
                if (
                    same_subject
                    and previous.segment == segment.id
                    and abs(previous.framing.cx - framing.cx) < DEAD_ZONE
                ):
                    framing.cx, framing.cy = previous.framing.cx, previous.framing.cy
                zoom_in = not zoom_in
                framing.zoom = PUNCH_ZOOM if zoom_in else 1.0
            shot = Shot(segment=segment.id, at=round(point - segment.start, 3), framing=framing)
            shots.append(shot)
            previous = shot
    return shots


def emphasis_guess(words: list[dict]) -> set[str]:
    """Without an LLM: numbers, exclamations and long words that end a sentence."""
    chosen = set()
    for word in words:
        text = word["text"]
        bare = text.strip(".,!?;:\"'")
        if (
            any(c.isdigit() for c in bare)
            or text.endswith("!")
            or text.endswith((".", "?"))
            and len(bare) >= 7
        ):
            chosen.add(word["id"])
    return chosen
