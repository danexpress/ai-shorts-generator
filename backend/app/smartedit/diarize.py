"""Who is speaking: speaker labels for a clip's words.

Speech is cut into short windows along the word timings, each window becomes a speaker
embedding (SpeechBrain ECAPA, Apache-2.0, downloaded once, no account or token), and the
embeddings are clustered by cosine distance. Labels are "A", "B", … in order of first
appearance. Windows too short to judge take their neighbours' label.

pyannote (WhisperX's diarizer) is not used: the WhisperX release that installs here
needs pyannote 3.x, which does not run with this torch/torchaudio.
"""

import logging
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)

RATE = 16_000
WINDOW = 1.6  # seconds of speech per embedding
MIN_WINDOW = 0.6  # shorter windows inherit a neighbour's label
DISTANCE = 0.7  # cosine distance: below this, two windows are the same voice
MAX_SPEAKERS = 4
WORD_GAP = 0.4  # a pause this long ends a window
SENTENCE_END = (".", "?", "!")  # a window also ends with a sentence (turns change there)
SINGLETON_MERGE = 0.5  # a one-window "speaker" this close to another cluster joins it


class Embedder(Protocol):
    key: str

    def embed(self, clips: list) -> list: ...  # numpy float32 arrays -> (n, d) embeddings


class EcapaEmbedder:
    key = "ecapa-voxceleb"

    def __init__(self, cache_dir: Path):
        try:
            from speechbrain.inference.speaker import EncoderClassifier
        except ImportError as exc:
            raise RuntimeError(
                "Speaker labels need the optional dependency: uv sync --extra smartedit"
            ) from exc
        self.model = EncoderClassifier.from_hparams(
            source="speechbrain/spkrec-ecapa-voxceleb",
            savedir=str(cache_dir / "ecapa-voxceleb"),
            run_opts={"device": "cpu"},
        )

    def embed(self, clips: list):
        import numpy as np
        import torch

        length = max(len(c) for c in clips)
        batch = np.zeros((len(clips), length), np.float32)
        lengths = []
        for i, clip in enumerate(clips):
            batch[i, : len(clip)] = clip
            lengths.append(len(clip) / length)
        with torch.no_grad():
            out = self.model.encode_batch(torch.from_numpy(batch), torch.tensor(lengths))
        return out.squeeze(1).numpy()


def speech_windows(words: list[dict]) -> list[tuple[float, float, list[int]]]:
    """(start, end, word indexes) windows of continuous speech, at most WINDOW long."""
    windows, current = [], []
    for i, word in enumerate(words):
        if current:
            first, last = words[current[0]], words[current[-1]]
            if (
                word["start"] - last["end"] >= WORD_GAP
                or word["end"] - first["start"] > WINDOW
                or last["text"].rstrip("\"')”’").endswith(SENTENCE_END)
            ):
                windows.append(current)
                current = []
        current.append(i)
    if current:
        windows.append(current)
    return [(words[w[0]]["start"], words[w[-1]]["end"], w) for w in windows]


def cluster(embeddings, distance: float = DISTANCE, max_speakers: int = MAX_SPEAKERS) -> list[int]:
    """Cluster labels (0, 1, …) by first appearance."""
    import numpy as np

    n = len(embeddings)
    if n < 2:
        return [0] * n
    from sklearn.cluster import AgglomerativeClustering

    vectors = np.asarray(embeddings, dtype=np.float64)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True) + 1e-9
    labels = None
    for threshold in (distance, distance + 0.1, distance + 0.2):
        labels = AgglomerativeClustering(
            n_clusters=None, metric="cosine", linkage="average", distance_threshold=threshold
        ).fit_predict(vectors)
        if len(set(labels)) <= max_speakers:
            break
    if len(set(labels)) > max_speakers:
        labels = AgglomerativeClustering(
            n_clusters=max_speakers, metric="cosine", linkage="average"
        ).fit_predict(vectors)
    labels = [int(x) for x in labels]
    # A "speaker" heard in one window only is usually a window that straddles two
    # voices: fold it into the closest cluster when it is clearly near one.
    distances = 1 - vectors @ vectors.T
    for index, label in enumerate(labels):
        if labels.count(label) != 1 or len(set(labels)) < 2:
            continue
        others = [j for j in range(n) if labels[j] != label]
        nearest = min(others, key=lambda j: distances[index, j])
        if distances[index, nearest] < SINGLETON_MERGE:
            labels[index] = labels[nearest]
    order = {}
    for label in labels:
        order.setdefault(label, len(order))
    return [order[label] for label in labels]


def label(index: int) -> str:
    return chr(ord("A") + index)


def assign_speakers(words: list[dict], audio, offset: float, embedder: Embedder) -> list[dict]:
    """Words with a "speaker" label. `audio` holds 16 kHz samples starting at `offset`
    seconds of source time."""
    if not words:
        return words
    windows = speech_windows(words)
    usable = [w for w in windows if w[1] - w[0] >= MIN_WINDOW]
    if len(usable) < 2:
        return [{**w, "speaker": "A"} for w in words]
    clips = []
    for start, end, _ in usable:
        a = max(0, int((start - offset) * RATE))
        b = max(a + 1, int((end - offset) * RATE))
        clips.append(audio[a:b])
    labels = cluster(embedder.embed(clips))
    by_window = {id(w): labels[i] for i, w in enumerate(usable)}
    # Short windows take the label of the nearest usable window in time.
    result = [dict(w) for w in words]
    for window in windows:
        if id(window) in by_window:
            value = by_window[id(window)]
        else:
            middle = (window[0] + window[1]) / 2
            nearest = min(usable, key=lambda u: abs((u[0] + u[1]) / 2 - middle))
            value = by_window[id(nearest)]
        for index in window[2]:
            result[index]["speaker"] = label(value)
    return result
