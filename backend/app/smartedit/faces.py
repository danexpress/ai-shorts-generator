"""Face tracking for 9:16 reframing: where each person's face is, and whose mouth moves.

Frames are sampled at SAMPLE_FPS from a small decode of the clip and run through
OpenCV's YuNet face detector (MIT licence, 230 KB). The model is downloaded once into
the shared models folder and checked against a pinned SHA-256. (OpenCV 5 removed the
old Haar cascade detector, so without YuNet, framing falls back to the frame centre.)

Each sample also records a "mouth motion" value per face: how much the lower third of
the face changed since the previous sample. Averaged over a speaker's words, it tells
which face belongs to which diarized speaker.

Results are cached per source digest and range (MEDIA_DIR/smartedit-cache/faces/).
"""

import hashlib
import json
import logging
import subprocess
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)

SAMPLE_FPS = 5
SAMPLE_WIDTH = 480
YUNET_FILE = "face_detection_yunet_2023mar.onnx"
YUNET_URL = (
    "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/" + YUNET_FILE
)
YUNET_SHA256 = "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"
MIN_SCORE = 0.7
SAME_FACE = 0.12  # centre distance (fraction of width) for one identity between samples
MIN_PRESENCE = 0.15  # an identity must appear in this share of samples to count
FACES_VERSION = "faces-v1"


class FacesUnavailable(RuntimeError):
    pass


@dataclass
class Face:
    cx: float  # centre, fractions of the frame
    cy: float
    w: float
    h: float
    score: float


class Detector(Protocol):
    key: str

    def detect(self, frame) -> list[Face]: ...


def models_dir(settings) -> Path:
    configured = getattr(settings, "smartedit_models_dir", "")
    return (
        Path(configured).expanduser()
        if configured
        else Path.home() / ".cache/ai-shorts-generator/models"
    )


def yunet_model(directory: Path) -> Path:
    """The YuNet model file, downloaded and verified on first use."""
    path = directory / YUNET_FILE
    if path.is_file():
        return path
    directory.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".part")
    try:
        with urllib.request.urlopen(YUNET_URL, timeout=60) as response:
            data = response.read(2_000_000)
    except OSError as exc:
        raise FacesUnavailable(f"Could not download the face model: {exc}") from exc
    if hashlib.sha256(data).hexdigest() != YUNET_SHA256:
        raise FacesUnavailable("The downloaded face model doesn't match its checksum.")
    partial.write_bytes(data)
    partial.replace(path)
    return path


class YuNetDetector:
    key = "yunet-2023mar"

    def __init__(self, model: Path):
        try:
            import cv2
        except ImportError as exc:
            raise FacesUnavailable("Face tracking needs: uv sync --extra smartedit") from exc
        self.cv2 = cv2
        self.detector = cv2.FaceDetectorYN.create(str(model), "", (320, 320), MIN_SCORE, 0.3, 50)
        self.size = None

    def detect(self, frame) -> list[Face]:
        height, width = frame.shape[:2]
        if self.size != (width, height):
            self.detector.setInputSize((width, height))
            self.size = (width, height)
        _, found = self.detector.detect(frame)
        faces = []
        for row in found if found is not None else []:
            x, y, w, h, score = (
                float(row[0]),
                float(row[1]),
                float(row[2]),
                float(row[3]),
                float(row[-1]),
            )
            faces.append(
                Face((x + w / 2) / width, (y + h / 2) / height, w / width, h / height, score)
            )
        return faces


def mouth_patch(frame, face: Face):
    """The lower third of a face, grey and 32x16, for comparing between samples."""
    import numpy as np

    height, width = frame.shape[:2]
    x0 = int((face.cx - face.w / 2) * width)
    x1 = int((face.cx + face.w / 2) * width)
    y0 = int((face.cy + face.h / 6) * height)
    y1 = int((face.cy + face.h / 2) * height)
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(width, x1), min(height, y1)
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    crop = frame[y0:y1, x0:x1].mean(axis=2)
    ys = np.linspace(0, crop.shape[0] - 1, 16).astype(int)
    xs = np.linspace(0, crop.shape[1] - 1, 32).astype(int)
    return crop[np.ix_(ys, xs)]


def decode_frames(ffmpeg, source, start, end, width, height):
    """Yield (source time, BGR frame) at SAMPLE_FPS, scaled to SAMPLE_WIDTH."""
    import numpy as np

    out_w = SAMPLE_WIDTH
    out_h = max(2, round(SAMPLE_WIDTH * height / width / 2) * 2)
    process = subprocess.Popen(
        [ffmpeg, "-nostdin", "-v", "error", "-ss", f"{start:.3f}", "-i", str(source)]
        + ["-t", f"{end - start:.3f}", "-map", "0:v:0"]
        + [
            "-vf",
            f"fps={SAMPLE_FPS},scale={out_w}:{out_h}",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    size, index = out_w * out_h * 3, 0
    try:
        while True:
            chunk = process.stdout.read(size)
            if len(chunk) < size:
                break
            yield (
                start + index / SAMPLE_FPS,
                np.frombuffer(chunk, np.uint8).reshape(out_h, out_w, 3),
            )
            index += 1
    finally:
        process.stdout.close()
        process.wait(timeout=60)


def sample_faces(frames, detector: Detector) -> list[dict]:
    """[{t, faces: [{cx, cy, w, h, score, motion}]}] from (time, frame) pairs."""
    samples, previous = [], []
    for t, frame in frames:
        faces = []
        for face in detector.detect(frame):
            patch = mouth_patch(frame, face)
            motion = None
            near = min(previous, key=lambda p: abs(p[0].cx - face.cx), default=None)
            if (
                patch is not None
                and near is not None
                and near[1] is not None
                and abs(near[0].cx - face.cx) < SAME_FACE
            ):
                motion = float(abs(patch - near[1]).mean() / 255)
            faces.append((face, patch, motion))
        previous = [(f, p) for f, p, _ in faces]
        samples.append(
            {
                "t": round(t, 3),
                "faces": [
                    {
                        "cx": round(f.cx, 4),
                        "cy": round(f.cy, 4),
                        "w": round(f.w, 4),
                        "h": round(f.h, 4),
                        "score": round(f.score, 3),
                        "motion": None if m is None else round(m, 4),
                    }
                    for f, _p, m in faces
                ],
            }
        )
    return samples


def identities(samples: list[dict]) -> list[dict]:
    """Group faces across samples into people by position. Adds "person" to each face and
    returns [{id, cx, cy, presence}] sorted left to right (people seen too rarely dropped)."""
    people: list[dict] = []
    for sample in samples:
        taken = set()
        for face in sorted(sample["faces"], key=lambda f: -f["w"]):
            best = min(
                (p for p in people if p["id"] not in taken),
                key=lambda p: abs(p["cx"] - face["cx"]),
                default=None,
            )
            if best is None or abs(best["cx"] - face["cx"]) > SAME_FACE:
                best = {"id": len(people), "cx": face["cx"], "cy": face["cy"], "count": 0}
                people.append(best)
            best["cx"] += (face["cx"] - best["cx"]) * 0.2
            best["cy"] += (face["cy"] - best["cy"]) * 0.2
            best["count"] += 1
            taken.add(best["id"])
            face["person"] = best["id"]
    total = max(1, len(samples))
    kept = [p for p in people if p["count"] / total >= MIN_PRESENCE]
    kept.sort(key=lambda p: p["cx"])
    renumber = {p["id"]: i for i, p in enumerate(kept)}
    for sample in samples:
        sample["faces"] = [
            {**f, "person": renumber[f["person"]]}
            for f in sample["faces"]
            if f.get("person") in renumber
        ]
    return [
        {
            "id": renumber[p["id"]],
            "cx": round(p["cx"], 4),
            "cy": round(p["cy"], 4),
            "presence": round(p["count"] / total, 3),
        }
        for p in kept
    ]


def cache_path(settings, key: dict) -> Path:
    digest = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
    return settings.media_dir / "smartedit-cache" / "faces" / f"{digest}.json"


def track(settings, *, source, source_digest, start, end, width, height, ffmpeg, detector) -> dict:
    """{"samples": [...], "people": [...]} for [start, end], cached by source and range."""
    key = {
        "v": FACES_VERSION,
        "source": source_digest or str(source),
        "range": [round(start, 3), round(end, 3)],
        "detector": detector.key,
    }
    path = cache_path(settings, key)
    if source_digest and path.is_file():
        return json.loads(path.read_text())
    samples = sample_faces(decode_frames(ffmpeg, source, start, end, width, height), detector)
    result = {"samples": samples, "people": identities(samples)}
    if source_digest:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result))
    logger.info("Tracked %d sample(s), %d person(s)", len(samples), len(result["people"]))
    return result


def build_detector(settings):
    try:
        return YuNetDetector(yunet_model(models_dir(settings)))
    except FacesUnavailable as exc:
        logger.warning("Face tracking disabled: %s", exc)
        return None
