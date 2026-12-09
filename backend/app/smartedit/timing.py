"""Word timings for one clip: forced alignment, confidence and speaker labels.

The stored transcript already has Whisper's word times. Smart Edit cuts between words,
so it re-aligns just the clip's stretch with WhisperX (wav2vec2 forced alignment), which
places word edges far more precisely, and records each word's alignment confidence.
Without WhisperX the transcript's times are used and the result is marked approximate.

Results are cached by source digest, range, transcript revision and method
(MEDIA_DIR/smartedit-cache/words/), so a second edit of the same clip is free.
"""

import hashlib
import json
import logging
import subprocess
import tempfile
import wave
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path

logger = logging.getLogger(__name__)

RATE = 16_000
MARGIN = 0.5  # seconds of audio kept around the clip so edge words align
SLACK = 0.3  # seconds each transcript segment's alignment window may grow
TIMING_VERSION = "timing-v1"


class TimingFailed(RuntimeError):
    pass


@dataclass
class ClipTiming:
    words: list[dict]  # {id, text, start, end, confidence, speaker?, estimated?}
    method: str  # whisperx | transcript
    approximate: bool
    speakers: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def public(self) -> dict:
        return {
            "method": self.method,
            "approximate": self.approximate,
            "speakers": self.speakers,
            "notes": self.notes,
            "wordCount": len(self.words),
        }


def transcript_words(segments: list[dict], start: float, end: float) -> list[dict]:
    """The clip's words from stored segments (w/s/e/p), each with a stable id and the
    segment it came from. A segment whose timing was replaced by a transcript edit holds
    one "word" with the whole sentence: it is split, times spread by length, estimated."""
    words = []
    for seg_index, segment in enumerate(segments):
        for word in segment.get("words", []):
            tokens = word["w"].split()
            if not tokens:
                continue
            spans = [(tokens[0], word["s"], word["e"])]
            if len(tokens) > 1:
                total = sum(len(t) for t in tokens)
                cursor, span, spans = word["s"], word["e"] - word["s"], []
                for token in tokens:
                    step = span * len(token) / total
                    spans.append((token, cursor, cursor + step))
                    cursor += step
            for text, s, e in spans:
                if start - 0.01 <= (s + e) / 2 <= end + 0.01:
                    item = {
                        "id": f"w{len(words)}",
                        "text": text,
                        "start": round(float(s), 3),
                        "end": round(float(e), 3),
                        "confidence": word.get("p"),
                        "segment": seg_index,
                    }
                    if len(tokens) > 1:
                        item["estimated"] = True
                    words.append(item)
    return words


def cut_audio(ffmpeg: str, source: Path, start: float, end: float, destination: Path) -> None:
    result = subprocess.run(
        [ffmpeg, "-nostdin", "-v", "error", "-y", "-ss", f"{start:.3f}", "-i", str(source)]
        + ["-t", f"{end - start:.3f}", "-map", "0:a:0", "-ac", "1", "-ar", str(RATE)]
        + ["-c:a", "pcm_s16le", str(destination)],
        capture_output=True,
        timeout=600,
        check=False,
    )
    if result.returncode or not destination.is_file():
        raise TimingFailed("The clip's audio could not be decoded.")


def read_samples(path: Path):
    import numpy as np

    with wave.open(str(path), "rb") as handle:
        frames = handle.readframes(handle.getnframes())
    return np.frombuffer(frames, np.int16).astype(np.float32) / 32768.0


def align_words(aligner, audio_path: Path, offset: float, words: list[dict], language: str):
    """Forced-align `words` (grouped by transcript segment) against audio starting at
    `offset` source seconds. Words the aligner can't place keep their old times."""
    groups: dict[int, list[dict]] = {}
    for word in words:
        groups.setdefault(word["segment"], []).append(word)
    ordered = list(groups.values())
    segments = []
    for index, group in enumerate(ordered):
        # WhisperX only searches inside each segment's window; Whisper's segment edges
        # can be a little off, so widen it by up to SLACK without reaching a neighbour.
        floor = ordered[index - 1][-1]["end"] if index else offset
        ceiling = ordered[index + 1][0]["start"] if index + 1 < len(ordered) else 1e9
        segments.append(
            {
                "start": max(0.0, max(floor, group[0]["start"] - SLACK) - offset),
                "end": min(ceiling, group[-1]["end"] + SLACK) - offset,
                "text": " ".join(w["text"] for w in group),
                "words": [
                    {"text": w["text"], "start": w["start"] - offset, "end": w["end"] - offset}
                    for w in group
                ],
            }
        )
    aligned = aligner.align(audio_path, {"language": language, "segments": segments})
    timed = [w for segment in aligned["segments"] for w in segment["words"]]
    if len(timed) != len(words):
        raise TimingFailed("The aligner returned a different number of words.")
    result, changed = [], 0
    for word, new in zip(words, timed):
        start, end = round(new["start"] + offset, 3), round(new["end"] + offset, 3)
        changed += (start, end) != (word["start"], word["end"])
        item = {**word, "start": start, "end": max(end, start + 0.01)}
        if new.get("confidence") is not None:
            item["confidence"] = new["confidence"]
        result.append(item)
    # Overlaps from independent segment alignment: end each word where the next begins.
    for a, b in pairwise(result):
        if a["end"] > b["start"]:
            a["end"] = max(a["start"] + 0.01, b["start"])
    return result, changed


def cache_path(settings, key: dict) -> Path:
    digest = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
    return settings.media_dir / "smartedit-cache" / "words" / f"{digest}.json"


def clip_timing(
    settings,
    *,
    source: Path,
    source_digest: str | None,
    revision: int,
    segments: list[dict],
    language: str,
    start: float,
    end: float,
    ffmpeg: str,
    aligner=None,
    embedder=None,
    audio: bool = True,
) -> ClipTiming:
    """Words of [start, end] with the best timing available. With `audio` False (demo
    processing, no real media) the transcript's own timing is used as-is."""
    words = transcript_words(segments, start, end)
    key = {
        "v": TIMING_VERSION,
        "source": source_digest or str(source),
        "revision": revision,
        "range": [round(start, 3), round(end, 3)],
        "aligner": getattr(aligner, "key", None),
        "embedder": getattr(embedder, "key", None),
    }
    path = cache_path(settings, key)
    if source_digest and path.is_file():
        return ClipTiming(**json.loads(path.read_text()))
    timing = ClipTiming(words, "transcript", True)
    if not words:
        timing.notes.append("No speech in this clip.")
        return timing
    if not audio:
        timing.notes.append("Demo processing: transcript timing is used as-is.")
        return timing
    with tempfile.TemporaryDirectory(prefix="smartedit-") as folder:
        offset = max(0.0, start - MARGIN)
        audio_path = Path(folder) / "clip.wav"
        cut_audio(ffmpeg, source, offset, end + MARGIN, audio_path)
        if aligner is not None:
            try:
                timing.words, changed = align_words(aligner, audio_path, offset, words, language)
                timing.method, timing.approximate = "whisperx", False
                logger.info("Aligned %d word(s), %d retimed", len(words), changed)
            except Exception as exc:  # noqa: BLE001 - alignment is best effort
                logger.warning("Word alignment failed, keeping transcript timing: %s", exc)
                timing.notes.append("Word alignment failed; timing is approximate.")
        else:
            timing.notes.append("WhisperX isn't installed; word timing is approximate.")
        if embedder is not None:
            from .diarize import assign_speakers

            try:
                timing.words = assign_speakers(
                    timing.words, read_samples(audio_path), offset, embedder
                )
                timing.speakers = sorted({w["speaker"] for w in timing.words if "speaker" in w})
            except Exception as exc:  # noqa: BLE001 - speaker labels are optional
                logger.warning("Speaker labelling failed: %s", exc)
                timing.notes.append("Speaker labels are unavailable for this clip.")
    if source_digest:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(timing.__dict__))
    return timing


def build_aligner(settings):
    """The configured aligner, or None (with a log line) when it can't load."""
    if settings.smartedit_align != "whisperx":
        return None
    try:
        from ..transcription.align import WhisperXAligner

        return WhisperXAligner()
    except RuntimeError as exc:
        logger.warning("%s", exc)
        return None


def build_embedder(settings):
    if not settings.smartedit_diarize:
        return None
    try:
        from .diarize import EcapaEmbedder

        return EcapaEmbedder(settings.media_dir / "smartedit-cache" / "models")
    except Exception as exc:  # noqa: BLE001 - missing package or model download failure
        logger.warning("Speaker labels disabled: %s", exc)
        return None
