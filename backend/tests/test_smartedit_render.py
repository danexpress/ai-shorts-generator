"""Smart Edit phase 5: loudness and music in the single pass, the render cache, cost and
time, retention, the Clip Factory stage, and a golden render."""

import json
import os
import subprocess
import time
from pathlib import Path

import av
import numpy as np
import pytest
from conftest import ready, rows
from PIL import Image
from test_factory import FakeBackend, clip_files, factory_source, settings  # noqa: F401
from test_smartedit_shots import real_source, reference, source, start  # noqa: F401

from app.campaigns.db_models import ClipFingerprintRecord
from app.campaigns.fingerprint import dhash
from app.db_models import RenderRecord
from app.factory.db_models import CostRecord, MomentRecord, VariantRecord
from app.factory.qa import QARunner
from app.factory.render import RenderPool
from app.renderer import ffmpeg_path
from app.smartedit.compile import FINAL, PREVIEW
from app.smartedit.db_models import EditRecord
from app.smartedit.edl import EDL, Framing, Meta, Music, Overlay, Segment, Shot, Source, Subtitles
from app.smartedit.factory import VARIATIONS
from app.smartedit.render import render_edl
from app.smartedit.service import SmartEditRunner
from app.story import audio as story_audio

GOLDEN = Path(__file__).parent / "fixtures" / "golden_smartedit.json"
DAY_MS = 86_400_000


def loudness(path: Path) -> dict:
    return story_audio.measure(ffmpeg_path(), path)


def band_energy(samples: np.ndarray, rate: int, low: float, high: float) -> float:
    spectrum = np.abs(np.fft.rfft(samples))
    freqs = np.fft.rfftfreq(len(samples), 1 / rate)
    return float(spectrum[(freqs >= low) & (freqs <= high)].sum())


def mono(path: Path, start: float, seconds: float) -> np.ndarray:
    with av.open(str(path)) as container:
        stream = container.streams.audio[0]
        chunks = [f.to_ndarray().mean(axis=0) for f in container.decode(audio=0)]
        rate = stream.rate
    samples = np.concatenate(chunks)
    return samples[int(start * rate) : int((start + seconds) * rate)], rate


def edl_for(*segments, **extra) -> EDL:
    return EDL(
        source=Source(project_id="p", duration=30, width=1920, height=1080, fps=30),
        segments=[Segment(id=f"s{i}", start=a, end=b) for i, (a, b) in enumerate(segments, 1)],
        **extra,
    )


# ---------- loudness and music ----------


def test_renders_land_at_minus_14_lufs(source, tmp_path, settings):
    out = tmp_path / "loud.mp4"
    render_edl(settings, edl_for((1.0, 6.0), (8.0, 12.0)), [], source, out, PREVIEW)
    measured = loudness(out)
    assert abs(float(measured["input_i"]) - (-14.0)) <= 1.0
    assert float(measured["input_tp"]) <= -1.0


def test_music_is_ducked_under_the_voice(source, tmp_path, settings):
    library = settings.media_dir / "story-library" / "music"
    library.mkdir(parents=True)
    subprocess.run(
        [
            ffmpeg_path(),
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=f=220:d=20",
            str(library / "bed.mp3"),
        ],
        check=True,
    )
    words = [{"id": "w0", "text": "talk", "start": 1.0, "end": 9.0}]
    clip = edl_for((1.0, 9.0))
    clip.audio.music = Music(track="bed.mp3", under_voice_db=18)
    out = tmp_path / "music.mp4"
    render_edl(settings, clip, words, source, out, PREVIEW)
    samples, rate = mono(out, 2.0, 3.0)
    voice = band_energy(samples, rate, 430, 450)
    bed = band_energy(samples, rate, 210, 230)
    assert bed > 0.01 * voice  # the music is there...
    ratio_db = 20 * np.log10(voice / bed)
    assert 12 <= ratio_db <= 26  # ...about 18 dB under the voice
    assert abs(float(loudness(out)["input_i"]) - (-14.0)) <= 1.0  # the mix as a whole


# ---------- cache, time and cost ----------


def prepared(client, headers, clock, database, settings, source, **body):
    project = ready(client, headers, clock, durationSec=30)
    real_source(database, settings, project, source)
    created = start(client, headers, project, draft="rules", **body)
    runner = SmartEditRunner(database, settings, clock)
    runner.run()
    return created["id"], runner


def test_an_unchanged_edit_reuses_its_render(
    client, headers, clock, database, settings, source, monkeypatch
):
    edit_id, runner = prepared(client, headers, clock, database, settings, source)
    calls = []
    import app.smartedit.service as service_module

    real = service_module.render_edl
    monkeypatch.setattr(
        service_module, "render_edl", lambda *a, **k: calls.append(1) or real(*a, **k)
    )
    for _ in range(2):
        client.post(
            f"/v1/smart-edits/{edit_id}/render", headers=headers, json={"quality": "preview"}
        )
        runner.run()
    edit = client.get(f"/v1/smart-edits/{edit_id}", headers=headers).json()
    assert len(calls) == 1 and edit["render"]["cached"] is True
    assert client.get(edit["render"]["previewUrl"]).status_code == 200
    data = edit["edl"]
    data["subtitles"]["preset"] = "boxed"  # a real change: rendered again
    client.put(
        f"/v1/smart-edits/{edit_id}/edl",
        headers=headers,
        json={"edl": data, "baseVersion": edit["version"]},
    )
    client.post(f"/v1/smart-edits/{edit_id}/render", headers=headers, json={"quality": "preview"})
    runner.run()
    edit = client.get(f"/v1/smart-edits/{edit_id}", headers=headers).json()
    assert len(calls) == 2 and edit["render"]["cached"] is False
    assert edit["render"]["seconds"] > 0 and edit["render"]["costUsd"] == 0.0
    for _ in range(2):  # finals are cached too: no second render record
        client.post(f"/v1/smart-edits/{edit_id}/render", headers=headers, json={"quality": "final"})
        runner.run()
    assert len(rows(database, RenderRecord)) == 1 and len(calls) == 3


# ---------- retention ----------


def test_previews_and_caches_expire(client, headers, clock, database, settings, source):
    edit_id, runner = prepared(client, headers, clock, database, settings, source)
    client.post(f"/v1/smart-edits/{edit_id}/render", headers=headers, json={"quality": "preview"})
    runner.run()
    previews = list((settings.media_dir / "smartedit-previews").glob("*.mp4"))
    assert len(previews) == 1
    cache = settings.media_dir / "smartedit-cache" / "search"
    cache.mkdir(parents=True)
    stale, fresh = cache / "old.json", cache / "new.json"
    stale.write_text("{}"), fresh.write_text("{}")
    os.utime(stale, (time.time() - 2 * 86_400, time.time() - 2 * 86_400))
    clock.advance(8 * 86_400)
    from app.retention import run_retention

    run_retention(database, settings, clock)  # the scheduled cleanup
    assert not previews[0].exists() and not stale.exists() and fresh.exists()
    assert rows(database, EditRecord)[0]["preview_name"] is None


# ---------- the Clip Factory stage ----------


def test_factory_variants_can_be_made_with_smart_edit(
    client,
    headers,
    database,
    settings,
    clock,
    factory_source,
):
    from test_factory import CAMPAIGN

    campaign_id = client.get("/v1/campaigns", headers=headers).json()[0]["id"]
    saved = client.put(
        f"/v1/campaigns/{campaign_id}", headers=headers, json={**CAMPAIGN, "smart_edit": True}
    )
    assert saved.json()["smart_edit"] is True
    moment = next(m for m in rows(database, MomentRecord) if m["status"] == "candidate")
    approved = client.post(f"/v1/factory/moments/{moment['id']}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    variants = [v for v in rows(database, VariantRecord) if v["moment_id"] == moment["id"]]
    assert {v["status"] for v in variants} == {"editing"}
    edits = {e["variant_id"]: e for e in rows(database, EditRecord)}
    looks = [(edits[v["id"]]["aggressiveness"], edits[v["id"]]["subtitle_style"]) for v in variants]
    assert len(set(looks)) == 3  # pacing and subtitle style differ per variant
    assert {e["hook_text"] for e in edits.values()} == {v["hook_text"] for v in variants}

    SmartEditRunner(database, settings, clock, models=list).run()
    assert {
        v["status"] for v in rows(database, VariantRecord) if v["moment_id"] == moment["id"]
    } == {"queued"}
    RenderPool(database, settings, clock, FakeBackend()).run()
    smart = [v for v in rows(database, VariantRecord) if v["moment_id"] == moment["id"]]
    assert {v["status"] for v in smart} == {"rendered"}, [v["error"] for v in smart]
    renders = {r["id"]: r for r in rows(database, RenderRecord)}
    for variant in smart:
        render = renders[variant["render_id"]]
        assert render["framing"] == "smart" and render["editId"] == edits[variant["id"]]["id"]
    fingerprints = {f["render_id"]: f for f in rows(database, ClipFingerprintRecord)}
    assert fingerprints[smart[0]["render_id"]]["source_ranges"]
    QARunner(database, settings, clock, ocr=lambda *a: None).run()
    checked = [v for v in rows(database, VariantRecord) if v["moment_id"] == moment["id"]]
    from app.factory.db_models import QAResultRecord

    ran = {
        r["check"]
        for r in rows(database, QAResultRecord)
        if r["variant_id"] in {v["id"] for v in checked}
    }
    assert {"black_frames", "face_cover", "subtitle_contrast", "clipping"} <= ran
    statuses = [v["qa_status"] for v in checked]
    assert statuses and set(statuses) <= {"passed", "discarded"}, statuses
    loud = [r for v in checked for r in (v["qa_reasons"] or []) if r.get("check") == "loudness"]
    assert all(r["status"] in ("pass", "fixed") for r in loud)
    # Local renders cost nothing (zero costs aren't written to factory_costs); time is kept.
    assert all(v["render_seconds"] > 0 and v["cost_usd"] == 0.0 for v in checked)
    assert not [c for c in rows(database, CostRecord) if c["ref_id"] in {v["id"] for v in smart}]


def test_variations_cycle_through_distinct_looks():
    assert len({(v["aggressiveness"], v["style"]) for v in VARIATIONS}) == len(VARIATIONS)


# ---------- golden render ----------


def golden_edl(tmp_path) -> tuple[EDL, dict]:
    card = tmp_path / "card.png"
    Image.new("RGB", (800, 600), (200, 40, 40)).save(card)
    clip = edl_for(
        (2.0, 4.0),
        (6.0, 8.5),
        shots=[
            Shot(segment="s1", framing=Framing(target="face", cx=0.4, cy=0.5)),
            Shot(segment="s1", at=1.0, framing=Framing(target="face", cx=0.4, cy=0.5, zoom=1.15)),
            Shot(segment="s2", framing=Framing(target="manual", cx=0.6, cy=0.5)),
        ],
        overlays=[
            Overlay(id="o1", asset_id="card", style="pip", position="top_right", start=2.8, end=4.0)
        ],
        subtitles=Subtitles(preset="bold-karaoke", words_per_line=2),
        meta=Meta(platform="any"),
    )
    return clip, {"card": (str(card), "image")}


GOLDEN_WORDS = [
    {"id": "w0", "text": "Golden", "start": 2.1, "end": 2.6},
    {"id": "w1", "text": "frames", "start": 2.7, "end": 3.3},
    {"id": "w2", "text": "never", "start": 6.2, "end": 6.7},
    {"id": "w3", "text": "drift", "start": 6.8, "end": 7.4},
]
GOLDEN_TIMES = [0.25, 0.9, 1.5, 2.2, 3.1, 4.2]
MAX_DISTANCE = 8  # of 64 bits: encoder-level noise passes, a moved crop or caption doesn't


def frame_hashes(path: Path, times) -> list[str]:
    hashes = []
    with av.open(str(path)) as container:
        frames = list(container.decode(video=0))
    for t in times:
        image = frames[round(t * 30)].to_image().convert("L").resize((9, 8), Image.LANCZOS)
        hashes.append(dhash(image.tobytes()))
    return hashes


@pytest.fixture(scope="module")
def pattern(tmp_path_factory) -> Path:
    """A textured 12 s source (FFmpeg's testsrc2), so frame hashes measure real detail."""
    path = tmp_path_factory.mktemp("golden") / "pattern.mp4"
    subprocess.run(
        [
            ffmpeg_path(), "-v", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=30:d=12",
            "-f", "lavfi", "-i", "sine=f=440:d=12:sample_rate=48000",
            "-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
    )  # fmt: skip
    return path


def test_golden_render_matches_its_reference_frames(pattern, tmp_path, settings):
    """Frame hashes at fixed times, against tests/fixtures/golden_smartedit.json
    (UPDATE_GOLDEN=1 rewrites it after an intended change to the output)."""
    source = pattern
    clip, files = golden_edl(tmp_path)
    out = tmp_path / "golden.mp4"
    render_edl(
        settings, clip, GOLDEN_WORDS, source, out, FINAL, assets=files, sizes={"card": (800, 600)}
    )
    hashes = frame_hashes(out, GOLDEN_TIMES)
    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN.write_text(json.dumps({"times": GOLDEN_TIMES, "hashes": hashes}, indent=2) + "\n")
    expected = json.loads(GOLDEN.read_text())
    assert expected["times"] == GOLDEN_TIMES
    distances = [
        (int(a, 16) ^ int(b, 16)).bit_count()
        for a, b in zip(hashes, expected["hashes"], strict=True)
    ]
    assert max(distances) <= MAX_DISTANCE, distances


def test_the_music_library_is_listed(client, headers, settings):
    library = settings.media_dir / "story-library" / "music"
    library.mkdir(parents=True)
    (library / "calm_piano.mp3").write_bytes(b"x")
    (library / "notes.txt").write_text("not audio")
    assert client.get("/v1/smart-edit-music", headers=headers).json() == [
        {"id": "calm_piano.mp3", "label": "calm piano"}
    ]
