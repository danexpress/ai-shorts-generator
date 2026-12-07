"""Clip Factory phase 2: automatic QA on real renders."""

import shutil
import subprocess

import imageio_ffmpeg
import pytest
from conftest import ready, rows
from test_factory import CAMPAIGN, clip_files, factory_source, settings  # noqa: F401 (fixtures)

from app.campaigns.db_models import ClipFingerprintRecord
from app.captions import formats
from app.captions.presets import CaptionPreset
from app.db_models import RenderRecord
from app.factory import qa
from app.factory.backends import LocalBackend
from app.factory.db_models import QAResultRecord, VariantRecord
from app.factory.render import RenderPool
from app.renderer import ffmpeg_path, render_short

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
needs_tesseract = pytest.mark.skipif(
    not shutil.which("tesseract"), reason="Tesseract not installed"
)


def make(path, video, audio, seconds=6, extra=()):
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"{video}:duration={seconds}",
         "-f", "lavfi", "-i", audio, "-t", str(seconds), *extra,
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
        check=True, capture_output=True, timeout=120,
    )  # fmt: skip
    return path


# ---------- measurements on real media ----------


def test_quiet_audio_is_normalized_to_minus_14_lufs(tmp_path):
    quiet = make(
        tmp_path / "quiet.mp4",
        "testsrc2=size=320x568:rate=10",
        "sine=frequency=300:sample_rate=48000,volume=0.05",
    )
    before = qa.measure_loudness(quiet, FFMPEG)
    assert before["input_i"] < -25
    assert qa.normalize_loudness(quiet, before, FFMPEG)
    after = qa.measure_loudness(quiet, FFMPEG)
    assert abs(after["input_i"] - qa.TARGET_LUFS) <= 1.5 and after["input_tp"] <= -0.5


def test_black_openings_and_silence_are_found(tmp_path):
    bad = make(
        tmp_path / "bad.mp4",
        "color=c=black:size=320x568:rate=10",
        "anullsrc=r=48000:cl=mono",
        extra=["-vf", "drawbox=x=0:y=0:w=320:h=568:color=white:t=fill:enable='gte(t,2)'"],
    )
    found = qa.black_and_silence(bad, FFMPEG)
    assert found["black"] and found["black"][0][0] < 0.3
    result = qa.QARunner.black_silence(None, bad, FFMPEG, 6)
    assert result["status"] == "fail" and "opens on a black frame" in result["detail"]
    assert "silence" in result["detail"]
    good = make(
        tmp_path / "good.mp4",
        "testsrc2=size=320x568:rate=10",
        "sine=frequency=300:sample_rate=48000",
    )
    assert qa.QARunner.black_silence(None, good, FFMPEG, 6)["status"] == "pass"


@needs_tesseract
def test_ocr_reads_the_burned_in_disclosure(tmp_path):
    from app.captions.presets import FONTS_DIR

    source = make(tmp_path / "src.mp4", "testsrc2=size=640x1136:rate=10", "sine=sample_rate=48000")
    out = tmp_path / "out.mp4"
    ass = formats.with_disclosure(None, "PAID PARTNERSHIP", 3.0)
    render_short(
        source, out, 0, 5, 1080, FFMPEG, framing="crop", captions_ass=ass, fonts_dir=FONTS_DIR
    )
    early = qa.ocr_frames(out, [0.5, 1.5, 2.5], FFMPEG)
    assert qa.disclosure_read("Paid partnership", early) >= 2
    late = qa.ocr_frames(out, [4.0], FFMPEG)
    assert qa.disclosure_read("Paid partnership", late) == 0


def test_disclosure_matching_needs_every_word_in_order():
    assert qa.disclosure_read("#ad", ["  #ad \n", "AD", "nothing"]) == 2
    assert (
        qa.disclosure_read(
            "Paid partnership with Acme", ["PAID PARTNERSHIP", "paid partnership with acme!"]
        )
        == 1
    )


# ---------- legibility (exact) ----------


def test_every_caption_style_with_hook_and_disclosure_is_legible():
    from app.captions.presets import PRESETS

    for preset in PRESETS:
        assert qa.legibility(preset, True, True, True) == [], preset


def test_illegible_layouts_are_named(monkeypatch):
    tiny = CaptionPreset(
        id="tiny", label="", description="", font_file="x", font_name="x", font_size=40,
        text_color="#777777", active_color="#777777", outline_color="#666666", outline=1, position=0.9,
    )  # fmt: skip
    monkeypatch.setattr(qa, "get_preset", lambda preset_id: tiny)
    problems = " ".join(qa.legibility("tiny", True, True, True))
    assert "40px" in problems and "contrast" in problems and "captions sit outside" in problems
    monkeypatch.setattr(formats, "DISCLOSURE_TOP", 120)  # under the platforms' top bar
    monkeypatch.setattr(formats, "HOOK_TOP", 180)  # into the disclosure band
    problems = " ".join(qa.legibility(None, False, True, True))
    assert "disclosure sit outside" in problems and "overlap" in problems


# ---------- the QA runner on real factory renders ----------


DISCLOSED = {
    **CAMPAIGN,
    "disclosure_text": "PAID PARTNERSHIP",
    "disclosure_placement": "on_screen",
    "disclosure_seconds": 3,
}


@pytest.fixture
def rendered(client, headers, database, settings, clock, factory_source):
    client.put(f"/v1/campaigns/{factory_source.campaign['id']}", headers=headers, json=DISCLOSED)
    assert RenderPool(database, settings, clock, LocalBackend(settings)).run(limit=1) == 1
    (variant,) = [v for v in rows(database, VariantRecord) if v["status"] == "rendered"]
    return variant


@needs_tesseract
def test_a_good_render_passes_qa_and_its_loudness_is_fixed(database, settings, clock, rendered):
    runner = qa.QARunner(database, settings, clock)
    assert runner.run() == 1
    variant = next(v for v in rows(database, VariantRecord) if v["id"] == rendered["id"])
    results = {
        r["check"]: r for r in rows(database, QAResultRecord) if r["variant_id"] == rendered["id"]
    }
    assert set(results) == {
        "brief",
        "duplicate",
        "disclosure_ocr",
        "legibility",
        "loudness",
        "black_silence",
    }
    assert results["disclosure_ocr"]["status"] == "pass", results["disclosure_ocr"]["detail"]
    assert results["loudness"]["status"] in ("pass", "fixed")
    assert variant["qa_status"] == "passed", results
    render = next(r for r in rows(database, RenderRecord) if r["id"] == rendered["render_id"])
    level = qa.measure_loudness(
        settings.media_dir / "renders" / render["storedName"], ffmpeg_path()
    )
    assert abs(level["input_i"] - qa.TARGET_LUFS) <= 1.5


def test_an_unreadable_disclosure_is_re_rendered_once_then_discarded(
    database, settings, clock, rendered
):
    runner = qa.QARunner(
        database, settings, clock, ocr=lambda path, times, ffmpeg: ["" for _ in times]
    )
    assert runner.run() == 1
    variant = next(v for v in rows(database, VariantRecord) if v["id"] == rendered["id"])
    assert (
        variant["status"] == "queued" and variant["qa_fixes"] == 1 and variant["render_id"] is None
    )
    assert rendered["render_id"] not in {
        r["id"] for r in rows(database, RenderRecord)
    }  # old render removed
    assert rendered["render_id"] not in {
        f["render_id"] for f in rows(database, ClipFingerprintRecord)
    }
    pool = RenderPool(database, settings, clock, LocalBackend(settings))
    assert pool.run(limit=1) == 1
    assert runner.run() == 1
    variant = next(v for v in rows(database, VariantRecord) if v["id"] == rendered["id"])
    assert variant["qa_status"] == "discarded"
    assert any("readable on only 0 of 3" in reason for reason in variant["qa_reasons"])


def test_footage_near_identical_to_another_campaign_is_discarded(
    client, headers, database, settings, clock, rendered
):
    other = client.post("/v1/campaigns", headers=headers, json={**CAMPAIGN, "name": "Rival"}).json()
    project = ready(client, headers, clock)
    client.post(
        f"/v1/campaigns/{other['id']}/sources", headers=headers, json={"projectId": project}
    )
    mine = next(
        f for f in rows(database, ClipFingerprintRecord) if f["render_id"] == rendered["render_id"]
    )
    with database.transaction() as session:
        session.add(ClipFingerprintRecord(render_id="rnd_rival", user_id=mine["user_id"], project_id=project,
                                          source_start=0, source_end=12, hashes=mine["hashes"], created_at=1))  # fmt: skip
    runner = qa.QARunner(
        database, settings, clock, ocr=lambda path, times, ffmpeg: ["PAID PARTNERSHIP"] * len(times)
    )
    runner.run()
    variant = next(v for v in rows(database, VariantRecord) if v["id"] == rendered["id"])
    assert variant["qa_status"] == "discarded"
    assert any('footage of "Rival"' in reason for reason in variant["qa_reasons"])


def test_qa_results_and_stages_are_visible_in_the_api(
    client, headers, database, settings, clock, rendered
):
    qa.QARunner(database, settings, clock, ocr=lambda p, t, f: ["PAID PARTNERSHIP"] * len(t)).run()
    results = client.get(f"/v1/factory/variants/{rendered['id']}/qa", headers=headers).json()
    assert {r["check"] for r in results} >= {"brief", "loudness", "legibility"}
    stages = client.get("/v1/factory", headers=headers).json()["stages"]
    assert stages.get("qa_passed", 0) + stages.get("qa_discarded", 0) == 1


def test_missing_tesseract_falls_back_to_the_burned_in_record(database, settings, clock, rendered):
    runner = qa.QARunner(database, settings, clock, ocr=lambda path, times, ffmpeg: None)
    runner.run()
    (result,) = [r for r in rows(database, QAResultRecord) if r["check"] == "disclosure_ocr"]
    assert result["status"] == "pass" and "OCR unavailable" in result["detail"]
