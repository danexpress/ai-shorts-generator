"""Smart Edit phase 6: cost and quality guards, and the command-line demo."""

import json
import subprocess
from dataclasses import replace

import pytest
from conftest import ready, rows
from test_smartedit_broll import FakeAI, FakeWeb, Judge, blue_is_good, maya, moment
from test_smartedit_render import pattern  # noqa: F401
from test_smartedit_shots import real_source, reference, source, start  # noqa: F401

from app.captions.presets import FONTS_DIR
from app.factory.db_models import OpsEventRecord
from app.renderer import caption_workdir, ffmpeg_path
from app.smartedit.broll import Chooser
from app.smartedit.edl import (
    EDL,
    EditRules,
    Framing,
    Meta,
    Overlay,
    Segment,
    Shot,
    Source,
    Subtitles,
)
from app.smartedit.quality import black_frames, clipping, face_cover, subtitle_contrast
from app.smartedit.service import SmartEditRunner
from app.smartedit.sources import Pexels, Pixabay, RateLimit, SearchCache
from app.smartedit.subtitles import build as build_subtitles


def run(args):
    subprocess.run([ffmpeg_path(), "-v", "error", "-y", *args], check=True)


# ---------- daily caps ----------


def chooser(database, settings, user, web, ai=None, cache=None):
    stock = [
        Pexels("k", client=web.client(), cache=cache, limit=RateLimit(50, 60)),
        Pixabay("k", client=web.client(), cache=cache, limit=RateLimit(50, 60)),
    ]
    return Chooser(
        database, settings, user_id=user, campaign_id=None, sponsored=False,
        rules=EditRules(allow_ai_images=ai is not None),  # never a real image model in tests
        now=1, ffmpeg=ffmpeg_path(), vision=Judge(blue_is_good), http=web.client(), stock=stock, ai=ai,
    )  # fmt: skip


def test_stock_requests_stop_at_the_daily_cap(client, database, settings, tmp_path):
    capped = replace(settings, smartedit_daily_stock_calls=1)
    web = FakeWeb()
    pick = chooser(database, capped, maya(database), web, cache=SearchCache(tmp_path))
    assert pick.choose(moment())["asset_id"]  # one Pexels request: within the cap
    searches = [r for r in web.requests if "api" in r.url.path or r.url.host == "api.pexels.com"]
    assert len(searches) == 1
    later = pick.choose(moment(id="m2", query="sunrise city"))  # a new search: over the cap
    reasons = [c.get("reason") or "" for c in later["candidates"]]
    assert later["asset_id"] is None and any("cap" in r for r in reasons)
    again = pick.choose(moment(id="m3"))  # the first query again: cached, costs no request
    assert again["asset_id"]
    events = [e for e in rows(database, OpsEventRecord) if e["kind"] == "budget_stock"]
    assert len(events) == 1  # alerted once a day


def test_ai_images_stop_at_the_daily_count_and_spend(client, database, settings):
    capped = replace(settings, smartedit_daily_images=1)
    ai = FakeAI()
    pick = chooser(database, capped, maya(database), FakeWeb(status=401), ai=ai)
    assert pick.choose(moment())["asset_id"]
    assert pick.choose(moment(id="m2", query="other"))["asset_id"] is None
    assert ai.calls == 1  # the second image was never generated

    class Paid(FakeAI):
        provider = type("P", (), {"cost_per_image": 0.04})()

    spend = replace(settings, smartedit_daily_images=50, smartedit_daily_image_usd=0.05)
    paid = Paid()
    pick = chooser(database, spend, maya(database), FakeWeb(status=401), ai=paid)
    pick.choose(moment(id="m4", query="a"))
    pick.choose(moment(id="m5", query="b"))
    assert paid.calls == 1  # 2 x $0.04 would pass the $0.05 cap


def test_ops_shows_smart_edit_usage(client, headers):
    view = client.get("/v1/factory/ops", headers=headers).json()
    usage = view["budget"]["smart_edit"]
    assert usage["stock_calls"] == 0 and usage["stock_cap"] == 100 and usage["images_cap"] == 20


# ---------- quality checks ----------


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    folder = tmp_path_factory.mktemp("quality")
    run(
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=480x854:r=30:d=1",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=480x854:r=30:d=0.3",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=480x854:r=30:d=1",
            "-filter_complex",
            "[0][1][2]concat=n=3:v=1:a=0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            str(folder / "black.mp4"),
        ]
    )
    run(
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=480x854:r=30:d=2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            str(folder / "clean.mp4"),
        ]
    )
    run(
        [
            "-f",
            "lavfi",
            "-i",
            "sine=f=440:d=2",
            "-af",
            "volume=8",
            "-c:a",
            "pcm_s16le",
            str(folder / "clipped.wav"),
        ]
    )
    run(
        [
            "-f",
            "lavfi",
            "-i",
            "sine=f=440:d=2",
            "-af",
            "volume=0.5",
            "-c:a",
            "pcm_s16le",
            str(folder / "quiet.wav"),
        ]
    )
    return folder  # fmt: skip


def test_black_frames_and_clipping_are_caught(clips):
    flagged = black_frames(clips / "black.mp4", ffmpeg_path())
    assert flagged["status"] == "fail" and "1.0" in flagged["detail"]
    assert black_frames(clips / "clean.mp4", ffmpeg_path())["status"] == "pass"
    assert clipping(clips / "clipped.wav", ffmpeg_path())["status"] == "fail"
    assert clipping(clips / "quiet.wav", ffmpeg_path())["status"] == "pass"


def faced_edl(style="pip", start=1.0, end=3.0):
    return EDL(
        source=Source(project_id="p", duration=30, width=1920, height=1080, fps=30),
        segments=[Segment(id="s1", start=10.0, end=15.0)],
        shots=[Shot(segment="s1", framing=Framing(target="face", cx=0.5, cy=0.5))],
        overlays=[
            Overlay(id="o1", asset_id="a", style=style, position="top_right", start=start, end=end)
        ],
        meta=Meta(),
    )


# A face in the upper right of the 9:16 crop (where a top-right inset goes), 10-15 s.
FACES = {
    "samples": [
        {"t": 10 + k / 5, "faces": [{"cx": 0.6, "cy": 0.25, "w": 0.06, "h": 0.15}]}
        for k in range(25)
    ]
}


def test_an_inset_may_not_cover_a_face_for_over_a_second():
    long = face_cover(faced_edl(start=1.0, end=3.0), FACES, {"a": (1600, 900)})
    assert long["status"] == "fail" and "covers the speaker's face for 2." in long["detail"]
    assert face_cover(faced_edl(start=1.0, end=1.8), FACES, {"a": (1600, 900)})["status"] == "pass"
    assert face_cover(faced_edl(style="cutaway"), FACES, {"a": (1600, 900)})["status"] == "pass"


def subtitled(tmp_path, background: str, preset: str):
    words = [
        {"id": "w0", "text": "Readable", "start": 0.2, "end": 0.9},
        {"id": "w1", "text": "text", "start": 1.0, "end": 1.6},
    ]
    clip = EDL(
        source=Source(project_id="p", duration=2), segments=[Segment(id="s1", start=0, end=1.8)],
        subtitles=Subtitles(preset=preset, placement="middle"), meta=Meta(),
    )  # fmt: skip
    ass, snapshot, _ = build_subtitles(clip, words)
    out = tmp_path / f"{preset}-{background}.mp4"
    work, ass_filter = caption_workdir(tmp_path, ass, FONTS_DIR)
    subprocess.run(
        [ffmpeg_path(need_subtitles=True), "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={background}:s=1080x1920:r=30:d=1.8",
         "-vf", ass_filter, "-c:v", "libx264", "-preset", "ultrafast", str(out)],
        check=True, cwd=work.name,
    )  # fmt: skip
    work.cleanup()
    return subtitle_contrast(out, ffmpeg_path(), snapshot, preset)


def test_subtitle_contrast_is_measured_against_the_picture(tmp_path):
    assert subtitled(tmp_path, "white", "minimal")["status"] == "fail"  # thin outline on white
    assert subtitled(tmp_path, "black", "minimal")["status"] == "pass"
    assert subtitled(tmp_path, "white", "bold-karaoke")["status"] == "pass"  # thick outline
    assert subtitled(tmp_path, "white", "boxed")["status"] == "pass"  # its own box


def test_final_renders_carry_their_quality_checks(
    client, headers, clock, database, settings, pattern
):
    project = ready(client, headers, clock, durationSec=30)
    real_source(database, settings, project, pattern)  # textured; the dark video reads as black
    created = start(client, headers, project, draft="rules")
    runner = SmartEditRunner(database, settings, clock)
    runner.run()
    client.post(
        f"/v1/smart-edits/{created['id']}/render", headers=headers, json={"quality": "final"}
    )
    runner.run()
    edit = client.get(f"/v1/smart-edits/{created['id']}", headers=headers).json()
    names = {c["check"]: c["status"] for c in edit["render"]["checks"]}
    assert set(names) == {"black_frames", "face_cover", "subtitle_contrast", "clipping"}
    assert names["clipping"] == "pass" and names["black_frames"] == "pass"


# ---------- the command line ----------


def test_the_demo_command_renders_a_clip(pattern, tmp_path, monkeypatch, capsys):
    video = pattern
    import app.smartedit.__main__ as cli

    segments = [
        {"start": 1.0, "end": 9.0, "text": "x", "words": [
            {"w": w, "s": 1.0 + i * 0.6, "e": 1.4 + i * 0.6} for i, w in enumerate(["So", "here", "is", "the", "thing,", "most", "people", "never", "check"])]}
    ]  # fmt: skip
    monkeypatch.setattr(cli, "transcribe", lambda *a: (segments, "en"))
    monkeypatch.setattr(cli, "build_aligner", lambda s: None)
    monkeypatch.setattr(cli, "build_embedder", lambda s: None)
    monkeypatch.setattr(cli, "build_detector", lambda s: None)
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path / "media"))
    out = tmp_path / "short.mp4"
    cli.main(
        [
            str(video),
            "--start",
            "1",
            "--end",
            "9",
            "--out",
            str(out),
            "--preview",
            "--style",
            "two-tone",
        ]
    )
    summary = json.loads(capsys.readouterr().out.split("\n", 3)[-1])
    assert (
        out.is_file()
        and summary["seconds"] > 0
        and summary["checks"]["clipping"].startswith("pass")
    )
    with pytest.raises(SystemExit):
        cli.main([str(video), "--start", "9", "--end", "1"])
