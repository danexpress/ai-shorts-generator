"""Cut candidates from word timings: silences, filler words and false starts.

Pure functions over source-time words ({id, text, start, end, confidence?}). Each
candidate says what it removes and why; `keep_ranges` turns the chosen candidates into
the stretches of source an edit keeps. How much is cut depends on the aggressiveness:

  light   only long silences and plain fillers ("um", "uh")
  medium  shorter silences, plus "you know" / "like" when used as fillers, false starts
  high    tight silences, and "like" / "you know" whenever set off by a pause
"""

import re
from dataclasses import asdict, dataclass
from itertools import pairwise

FILLERS = {"um", "umm", "uh", "uhh", "uhm", "er", "erm", "ah", "hmm", "mm", "mhm"}
# "you know" is a question or an object, not a filler, after these.
YOU_KNOW_NOT_AFTER = {"do", "did", "don't", "dont", "if", "would", "will", "can", "how"}
# "you know what/how/when…" introduces a clause.
YOU_KNOW_NOT_BEFORE = {"what", "how", "when", "where", "why", "who", "that", "the", "it"}
TRAILING_PUNCT = re.compile(r"[,.!?;:…]$")
CUT_OFF = re.compile(r"[-—–]$")


@dataclass(frozen=True)
class Level:
    silence: float  # a gap at least this long is cut
    keep: float  # breath kept in total around a cut silence
    contextual_fillers: bool  # "like", "you know"
    pause_fillers: bool  # contextual fillers count when set off by a pause alone
    false_starts: bool


LEVELS = {
    "light": Level(silence=0.8, keep=0.3, contextual_fillers=False, pause_fillers=False, false_starts=False),
    "medium": Level(silence=0.5, keep=0.2, contextual_fillers=True, pause_fillers=False, false_starts=True),
    "high": Level(silence=0.3, keep=0.12, contextual_fillers=True, pause_fillers=True, false_starts=True),
}  # fmt: skip
PAUSE = 0.15  # a gap this long sets a word off from its neighbours
MERGE_GAP = 0.05


@dataclass
class Cut:
    kind: str  # silence | filler | false_start
    start: float
    end: float
    words: list[str]  # ids of the words removed
    reason: str
    confidence: float = 1.0

    def public(self) -> dict:
        data = asdict(self)
        data["start"], data["end"] = round(self.start, 3), round(self.end, 3)
        return data


def norm(text: str) -> str:
    return re.sub(r"[^\w']", "", text.lower())


def gap_before(words, i) -> float:
    return words[i]["start"] - words[i - 1]["end"] if i > 0 else 99.0


def gap_after(words, i) -> float:
    return words[i + 1]["start"] - words[i]["end"] if i + 1 < len(words) else 99.0


def silences(words: list[dict], start: float, end: float, level: Level) -> list[Cut]:
    cuts = []
    times = [(start, start)] + [(w["start"], w["end"]) for w in words] + [(end, end)]
    for (_, prev_end), (next_start, _) in pairwise(times):
        gap = next_start - prev_end
        if gap < level.silence:
            continue
        lead = level.keep / 2 if prev_end > start else 0.0
        tail = level.keep / 2 if next_start < end else 0.0
        a, b = prev_end + lead, next_start - tail
        if b - a > MERGE_GAP:
            cuts.append(Cut("silence", a, b, [], f"{gap:.1f} s pause"))
    return cuts


def fillers(words: list[dict], level: Level) -> list[Cut]:
    cuts = []
    for i, word in enumerate(words):
        token = norm(word["text"])
        if token in FILLERS:
            cuts.append(Cut("filler", word["start"], word["end"], [word["id"]], f'"{token}"'))
            continue
        if not level.contextual_fillers:
            continue
        set_off = gap_before(words, i) >= PAUSE and gap_after(words, i) >= PAUSE
        # "it was, like, huge": commas on both sides mark the filler use.
        bracketed = bool(TRAILING_PUNCT.search(word["text"])) and (
            i > 0 and bool(TRAILING_PUNCT.search(words[i - 1]["text"]))
        )
        if token == "like" and (bracketed or (level.pause_fillers and set_off)):
            cuts.append(Cut("filler", word["start"], word["end"], [word["id"]], '"like"', 0.7))
        if token == "you" and i + 1 < len(words) and norm(words[i + 1]["text"]) == "know":
            after = words[i + 1]
            before = norm(words[i - 1]["text"]) if i > 0 else ""
            following = norm(words[i + 2]["text"]) if i + 2 < len(words) else ""
            if before in YOU_KNOW_NOT_AFTER or following in YOU_KNOW_NOT_BEFORE:
                continue
            closed = bool(TRAILING_PUNCT.search(after["text"]))
            paused = gap_after(words, i + 1) >= PAUSE
            if closed or (level.pause_fillers and paused):
                cuts.append(
                    Cut(
                        "filler",
                        word["start"],
                        after["end"],
                        [word["id"], after["id"]],
                        '"you know"',
                        0.7,
                    )
                )
    return cuts


def false_starts(words: list[dict]) -> list[Cut]:
    """A phrase said twice in a row ("so we, so we decided") keeps the second take;
    a word cut off mid-way ("wh- what") is removed."""
    cuts, i = [], 0
    tokens = [norm(w["text"]) for w in words]
    while i < len(words):
        if CUT_OFF.search(words[i]["text"]) and i + 1 < len(words):
            cuts.append(
                Cut(
                    "false_start",
                    words[i]["start"],
                    words[i + 1]["start"],
                    [words[i]["id"]],
                    f'cut-off "{words[i]["text"]}"',
                    0.8,
                )
            )
            i += 1
            continue
        for n in (3, 2, 1):
            first, second = tokens[i : i + n], tokens[i + n : i + 2 * n]
            if len(second) == n and first == second and all(first):
                if n == 1 and first[0] in {"very", "really", "no", "so", "bye", "ha", "go"}:
                    break  # emphasis, not a restart ("very very good")
                cuts.append(
                    Cut(
                        "false_start",
                        words[i]["start"],
                        words[i + n]["start"],
                        [w["id"] for w in words[i : i + n]],
                        f'repeated "{" ".join(w["text"] for w in words[i : i + n])}"',
                        0.85,
                    )
                )
                i += n - 1
                break
        i += 1
    return cuts


def find_cuts(words: list[dict], start: float, end: float, aggressiveness: str) -> list[Cut]:
    """Candidates for one clip [start, end], in time order. "off" finds none."""
    level = LEVELS.get(aggressiveness)
    if level is None:
        return []
    inside = [w for w in words if start - 0.01 <= w["start"] and w["end"] <= end + 0.01]
    cuts = silences(inside, start, end, level) + fillers(inside, level)
    if level.false_starts:
        cuts += false_starts(inside)
    return sorted(cuts, key=lambda c: (c.start, c.end))


def merge(cuts: list[Cut]) -> list[tuple[float, float]]:
    """The union of the cuts as sorted, non-overlapping (start, end) intervals."""
    spans = []
    for cut in sorted(cuts, key=lambda c: c.start):
        if spans and cut.start <= spans[-1][1] + MERGE_GAP:
            spans[-1][1] = max(spans[-1][1], cut.end)
        else:
            spans.append([cut.start, cut.end])
    return [(a, b) for a, b in spans]


def keep_ranges(
    start: float, end: float, cuts: list[Cut], min_keep: float = 0.25
) -> list[tuple[float, float]]:
    """The source stretches left after removing `cuts`; slivers shorter than `min_keep`
    are dropped (they would flash by)."""
    kept, cursor = [], start
    for a, b in merge(cuts):
        a, b = max(a, start), min(b, end)
        if b <= cursor:
            continue
        if a - cursor >= min_keep:
            kept.append((round(cursor, 3), round(a, 3)))
        cursor = max(cursor, b)
    if end - cursor >= min_keep:
        kept.append((round(cursor, 3), round(end, 3)))
    return kept
