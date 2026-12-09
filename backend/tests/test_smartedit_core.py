"""Smart Edit phase 1: word timing, speaker labels, cut candidates and the EDL core."""

import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest
from conftest import assert_error, login, ready, rows

from app.smartedit import timing as timing_module
from app.smartedit.cutfinder import LEVELS, false_starts, fillers, find_cuts, keep_ranges, merge
from app.smartedit.db_models import EditRecord, EditVersionRecord
from app.smartedit.diarize import assign_speakers, cluster, speech_windows
from app.smartedit.draft import rules_edl
from app.smartedit.edl import (
    EDL,
    Context,
    CutMap,
    EditRules,
    Framing,
    Meta,
    Music,
    Overlay,
    Segment,
    Shot,
    Source,
    validate,
)
from app.smartedit.service import SmartEditRunner
from app.smartedit.timing import align_words, clip_timing, transcript_words


def w(i, text, start, end, **extra):
    return {"id": f"w{i}", "text": text, "start": start, "end": end, **extra}


def sentence(spec):
    """[(text, start, end), …] -> words with ids."""
    return [w(i, t, s, e) for i, (t, s, e) in enumerate(spec)]


WORDS = sentence(
    [
        ("So", 10.0, 10.2),
        ("here's", 10.25, 10.5),
        ("the", 10.55, 10.65),
        ("thing.", 10.7, 11.0),
        ("Um,", 11.1, 11.4),
        ("most", 12.4, 12.6),  # 1.0 s pause before
        ("people", 12.65, 13.0),
        ("never,", 13.05, 13.3),
        ("never", 13.4, 13.6),
        ("check.", 13.65, 14.0),
    ]
)


def edl(*segments, **kwargs):
    return EDL(
        source=Source(project_id="prj_1", duration=60, width=1920, height=1080, fps=30),
        segments=[Segment(id=f"s{i}", start=a, end=b) for i, (a, b) in enumerate(segments, 1)],
        **kwargs,
    )


def ctx(**kwargs):
    return Context(source_duration=60, words=WORDS, presets={"clean-bold"}, **kwargs)


# ---------- cut candidates ----------


def test_silences_fillers_and_false_starts_are_found():
    cuts = find_cuts(WORDS, 10.0, 14.0, "medium")
    kinds = [(c.kind, c.words) for c in cuts]
    assert ("filler", ["w4"]) in kinds  # "Um,"
    assert ("false_start", ["w7"]) in kinds  # "never, never" keeps the second take
    silence = next(c for c in cuts if c.kind == "silence")
    assert silence.start == pytest.approx(11.5) and silence.end == pytest.approx(12.3)


def test_aggressiveness_changes_what_is_cut():
    light = find_cuts(WORDS, 10.0, 14.0, "light")
    assert {c.kind for c in light} == {"silence", "filler"}  # no false starts
    assert find_cuts(WORDS, 10.0, 14.0, "off") == []
    gaps = sentence([("a", 0, 0.2), ("b", 0.6, 0.8)])  # 0.4 s pause
    assert not [c for c in find_cuts(gaps, 0, 0.8, "medium") if c.kind == "silence"]
    assert [c for c in find_cuts(gaps, 0, 0.8, "high") if c.kind == "silence"]


def test_like_and_you_know_count_only_as_fillers():
    words = sentence(
        [
            ("it", 0, 0.1), ("was,", 0.15, 0.3), ("like,", 0.35, 0.5), ("huge.", 0.55, 0.8),
            ("I", 1.0, 1.1), ("like", 1.15, 1.3), ("it.", 1.35, 1.5),
            ("You", 2.0, 2.1), ("know,", 2.15, 2.3), ("prices", 2.35, 2.6),
            ("do", 3.0, 3.1), ("you", 3.15, 3.2), ("know", 3.25, 3.4), ("why?", 3.45, 3.6),
            ("you", 4.0, 4.1), ("know", 4.15, 4.3), ("what", 4.35, 4.5),
        ]
    )  # fmt: skip
    found = {tuple(c.words) for c in fillers(words, LEVELS["medium"])}
    assert found == {("w2",), ("w7", "w8")}
    assert fillers(words, LEVELS["light"]) == []


def test_cut_off_words_and_repeated_phrases_are_false_starts():
    words = sentence(
        [("so", 0, 0.1), ("we", 0.15, 0.3), ("so", 0.5, 0.6), ("we", 0.65, 0.8),
         ("decided", 0.85, 1.2), ("wh-", 1.4, 1.5), ("what", 1.6, 1.8),
         ("very", 2.0, 2.2), ("very", 2.25, 2.5), ("good", 2.55, 2.8)]
    )  # fmt: skip
    cuts = false_starts(words)
    assert [(c.words, c.start, c.end) for c in cuts] == [
        (["w0", "w1"], 0, 0.5),
        (["w5"], 1.4, 1.6),
    ]  # "very very" is emphasis


def test_keep_ranges_merges_cuts_and_drops_slivers():
    cuts = find_cuts(WORDS, 10.0, 14.0, "medium")
    spans = merge(cuts)
    assert all(b > a for a, b in spans) and all(
        spans[i][1] < spans[i + 1][0] for i in range(len(spans) - 1)
    )
    kept = keep_ranges(10.0, 14.0, cuts)
    assert kept[0][0] == 10.0 and kept[-1][1] == 14.0
    assert all(b - a >= 0.25 for a, b in kept)
    total = sum(b - a for a, b in kept)
    assert 2.0 < total < 3.6  # pause, "Um" and the first "never" are gone


# ---------- cut map ----------


def test_cut_map_converts_times_both_ways():
    cut_map = CutMap(edl((10.0, 11.0), (12.4, 14.0)).segments)
    assert cut_map.duration == 2.6
    assert cut_map.to_output(10.5) == 0.5
    assert cut_map.to_output(11.5) is None  # removed
    assert cut_map.to_output(12.4) == 1.0
    assert cut_map.to_source(1.5) == ("s2", 12.9)
    assert cut_map.cuts() == [1.0]


def test_words_are_retimed_through_the_cuts():
    cut_map = CutMap(edl((10.0, 11.0), (12.4, 14.0)).segments)
    words = cut_map.words(WORDS)
    assert [x["id"] for x in words] == ["w0", "w1", "w2", "w3", "w5", "w6", "w7", "w8", "w9"]
    most = next(x for x in words if x["id"] == "w5")
    assert (most["start"], most["end"]) == (1.0, 1.2)  # 12.4 s source -> 1.0 s output


def test_montage_puts_a_later_hook_first():
    clip = edl((13.4, 14.0), (10.0, 11.0), meta=Meta(montage=True))
    clip.segments[0].role = "hook"
    cut_map = CutMap(clip.segments)
    words = cut_map.words(WORDS)
    assert [x["text"] for x in words[:2]] == ["never", "check."]
    assert words[2]["start"] == pytest.approx(0.6)


# ---------- validation ----------


def test_a_good_edl_passes_and_cuts_through_words_are_snapped():
    result = validate(edl((10.0, 11.05), (12.5, 14.0)), ctx())
    assert result.ok
    assert result.edl.segments[1].start == 12.4  # 12.5 was inside "most" (12.4-12.6)
    assert any("between words" in f for f in result.fixes)


def test_structural_problems_are_rejected():
    assert "outside the source" in validate(edl((50.0, 70.0)), ctx()).errors[0]
    assert "same footage twice" in " ".join(validate(edl((10, 12), (11, 13)), ctx()).errors)
    assert "source order" in " ".join(validate(edl((12.4, 14), (10, 11)), ctx()).errors)
    assert "at least" in validate(edl((10.21, 10.24)), ctx()).errors[0]  # between words
    short = validate(edl((10.0, 11.0)), ctx(min_seconds=5))
    assert not short.ok and "at least 5.00 s" in short.errors[0]


def test_montage_needs_a_short_hook_first():
    clip = edl((13.4, 14.0), (10.0, 11.0), meta=Meta(montage=True))
    assert "must be the hook" in validate(clip, ctx()).errors[0]
    clip.segments[0].role = "hook"
    assert validate(clip, ctx()).ok
    long_hook = edl((12.4, 16.0), (10.0, 11.0), meta=Meta(montage=True))
    long_hook.segments[0].role = "hook"
    assert "at most 3.00 s" in validate(long_hook, ctx()).errors[0]


def test_dead_air_before_the_first_word_is_trimmed():
    result = validate(edl((11.4, 14.0)), ctx())  # "most" starts at 12.4
    assert result.ok and result.edl.segments[0].start == pytest.approx(12.32)


def test_shots_stay_inside_the_frame_and_on_real_segments():
    clip = edl((10.0, 14.0))
    clip.shots = [
        Shot(segment="s1", framing=Framing(target="manual", cx=0.99, zoom=1.2)),
        Shot(segment="s9"),
    ]
    result = validate(clip, ctx())
    assert "doesn't exist" in result.errors[0]
    clip.shots = clip.shots[:1]
    result = validate(clip, ctx())
    half = (1080 * 1080 / 1920) / 1920 / 1.2 / 2  # 9:16 slice of 16:9, zoomed
    assert result.ok and result.edl.shots[0].framing.cx == pytest.approx(1 - half, abs=1e-3)
    speaker = edl((10.0, 14.0))
    speaker.shots = [Shot(segment="s1", framing=Framing(target="speaker", speaker="C"))]
    assert "doesn't speak" in validate(speaker, ctx(speakers={"A", "B"})).errors[0]


def test_overlays_need_existing_licensed_assets_and_no_clashes():
    assets = {"a1": {"kind": "stock", "licence": "Pexels"}, "a2": {"kind": "ai", "licence": None}}
    clip = edl((10.0, 14.0))
    clip.overlays = [
        Overlay(id="o1", asset_id="a1", start=0.5, end=2.0),
        Overlay(id="o2", asset_id="gone", start=2.5, end=3.5),
    ]
    result = validate(clip, ctx(assets=assets))
    assert result.ok and [o.id for o in result.edl.overlays] == ["o1"]
    assert any("no longer exists" in f for f in result.fixes)
    clip.overlays = [Overlay(id="o3", asset_id="a2", start=0.5, end=2.0)]
    assert "no recorded licence" in validate(clip, ctx(assets=assets)).errors[0]
    clip.overlays = [
        Overlay(id="o1", asset_id="a1", start=0.5, end=2.0),
        Overlay(id="o4", asset_id="a1", start=1.5, end=3.0),
    ]
    assert "overlap" in validate(clip, ctx(assets=assets)).errors[0]


def test_campaign_rules_block_what_the_brief_bans():
    assets = {"st": {"kind": "stock", "licence": "Pexels"}, "ai": {"kind": "ai", "licence": "own"}}
    jump = edl((10.0, 11.0), (12.4, 14.0))
    assert "bans edits" in validate(jump, ctx(rules=EditRules(allow_edits=False))).errors[0]
    zoom = edl((10.0, 14.0))
    zoom.shots = [Shot(segment="s1", framing=Framing(zoom=1.15))]
    assert "punch-in" in validate(zoom, ctx(rules=EditRules(allow_edits=False))).errors[0]
    stock = edl((10.0, 14.0))
    stock.overlays = [Overlay(id="o1", asset_id="st", start=0.5, end=2.0)]
    assert (
        "bans B-roll"
        in validate(stock, ctx(assets=assets, rules=EditRules(allow_broll=False))).errors[0]
    )
    assert (
        "stock" in validate(stock, ctx(assets=assets, rules=EditRules(allow_stock=False))).errors[0]
    )
    assert validate(stock, ctx(assets=assets, rules=EditRules(allow_ai_images=False))).ok
    stock.overlays[0].asset_id = "ai"
    assert (
        "AI-generated"
        in validate(stock, ctx(assets=assets, rules=EditRules(allow_ai_images=False))).errors[0]
    )
    tune = edl((10.0, 14.0))
    tune.audio.music = Music(track="beat.mp3")
    assert "music" in validate(tune, ctx(rules=EditRules(allow_music=False))).errors[0]
    assert "music library" in validate(tune, ctx(music_tracks=set())).errors[0]


def test_schema_rejects_unknown_fields_and_bad_values():
    with pytest.raises(ValueError):
        EDL.model_validate({"source": {"project_id": "p", "duration": 5}, "segments": [], "x": 1})
    with pytest.raises(ValueError):
        Framing(zoom=3.0)
    with pytest.raises(ValueError):
        EDL.model_validate({"source": {"project_id": "p", "duration": 5}, "segments": []})
    clip = edl((10.0, 14.0))
    clip.subtitles.preset = "comic-sans"
    clip.subtitles.emphasis = ["w1", "w999"]
    result = validate(clip, ctx())
    assert "Unknown subtitle style" in result.errors[0]
    clip.subtitles.preset = "clean-bold"
    assert validate(clip, ctx()).edl.subtitles.emphasis == ["w1"]


def test_rules_draft_is_a_valid_jump_cut_edit():
    draft = rules_edl(
        project_id="prj_1", duration=60, width=1920, height=1080, fps=30,
        start=10.0, end=14.0, words=WORDS, aggressiveness="medium",
    )  # fmt: skip
    assert len(draft.segments) >= 2 and len(draft.shots) == len(draft.segments)
    assert validate(draft, ctx()).ok


# ---------- word timing ----------


def test_transcript_words_keep_confidence_and_split_edited_segments():
    segments = [
        {"words": [{"w": "Hello", "s": 1.0, "e": 1.4, "p": 0.9}]},
        {"words": [{"w": "edited whole line", "s": 2.0, "e": 3.6}]},
    ]
    words = transcript_words(segments, 0, 10)
    assert [x["id"] for x in words] == ["w0", "w1", "w2", "w3"]
    assert words[0]["confidence"] == 0.9 and words[0]["segment"] == 0
    assert words[1]["estimated"] and words[3]["end"] == pytest.approx(3.6)


class ShiftAligner:
    """Moves every word 0.1 s later (in the clip's own time) and scores it."""

    key = "shift"

    def __init__(self):
        self.calls = []

    def align(self, path, result):
        self.calls.append(result)
        return {
            **result,
            "segments": [
                {
                    **seg,
                    "words": [
                        {**x, "start": x["start"] + 0.1, "end": x["end"] + 0.1, "confidence": 0.8}
                        for x in seg["words"]
                    ],
                }
                for seg in result["segments"]
            ],
        }


def test_alignment_works_in_clip_time_and_maps_back():
    words = transcript_words(
        [{"words": [{"w": "a", "s": 20.0, "e": 20.3}, {"w": "b", "s": 20.4, "e": 20.6}]}], 19, 21
    )
    aligner = ShiftAligner()
    result, changed = align_words(aligner, Path("x.wav"), 19.5, words, "en")
    assert aligner.calls[0]["segments"][0]["words"][0]["start"] == pytest.approx(0.5)
    assert [(x["start"], x["confidence"]) for x in result] == [(20.1, 0.8), (20.5, 0.8)]
    assert changed == 2


@pytest.fixture
def speech(tmp_path):
    """A 6 s file: a 220 Hz tone (0.5-2.5 s) and a 660 Hz tone (3.5-5.5 s)."""
    from app.renderer import ffmpeg_path

    path = tmp_path / "speech.wav"
    tones = (
        "sine=f=220:d=6,volume='if(between(t,0.5,2.5),1,0)':eval=frame[a];"
        "sine=f=660:d=6,volume='if(between(t,3.5,5.5),1,0)':eval=frame[b];"
        "[a][b]amix=inputs=2:normalize=0"
    )
    subprocess.run(
        [ffmpeg_path(), "-v", "error", "-y", "-filter_complex", tones, "-ar", "16000", str(path)],
        check=True,
    )
    return path


class PitchEmbedder:
    """Stands in for ECAPA: the embedding is the window's dominant frequency band."""

    key = "pitch"

    def embed(self, clips):
        out = []
        for clip in clips:
            spectrum = np.abs(np.fft.rfft(clip))
            low = spectrum[: len(spectrum) * 400 // 8000].sum()
            high = spectrum[len(spectrum) * 400 // 8000 :].sum()
            out.append([low**2, high**2])  # squared: two clearly separate voices
        return np.array(out)


def test_speakers_are_labelled_by_voice(speech, settings):
    spec = [(f"x{i}", 0.5 + i * 0.4, 0.8 + i * 0.4) for i in range(5)]
    spec += [(f"y{i}", 3.5 + i * 0.4, 3.8 + i * 0.4) for i in range(5)]
    words = sentence(spec)
    for word in words:
        word["segment"] = 0
    windows = speech_windows(words)
    assert not [x for x in windows if x[0] < 3.0 < x[1]]  # no window spans the pause
    labelled = assign_speakers(words, timing_module.read_samples(speech), 0.0, PitchEmbedder())
    assert [x["speaker"] for x in labelled] == ["A"] * 5 + ["B"] * 5


def test_clustering_groups_similar_voices():
    rng = np.random.default_rng(1)
    a, b = rng.normal(size=192), rng.normal(size=192)
    vectors = [a + rng.normal(scale=0.05, size=192) for _ in range(4)]
    vectors += [b + rng.normal(scale=0.05, size=192) for _ in range(3)]
    assert cluster(vectors) == [0, 0, 0, 0, 1, 1, 1]
    assert cluster(vectors[:1]) == [0]


def test_clip_timing_aligns_labels_and_caches(speech, settings):
    segments = [
        {"words": [{"w": f"x{i}", "s": 0.5 + i * 0.4, "e": 0.8 + i * 0.4} for i in range(5)]},
        {"words": [{"w": f"y{i}", "s": 3.5 + i * 0.4, "e": 3.8 + i * 0.4} for i in range(5)]},
    ]
    from app.renderer import ffmpeg_path

    args = {
        "source": speech, "source_digest": "d" * 64, "revision": 1, "segments": segments,
        "language": "en", "start": 0.5, "end": 5.5, "ffmpeg": ffmpeg_path(),
    }  # fmt: skip
    aligner = ShiftAligner()
    result = clip_timing(settings, aligner=aligner, embedder=PitchEmbedder(), **args)
    assert result.method == "whisperx" and not result.approximate
    assert result.speakers == ["A", "B"] and result.words[0]["start"] == pytest.approx(0.6)
    again = clip_timing(settings, aligner=aligner, embedder=PitchEmbedder(), **args)
    assert len(aligner.calls) == 1 and again.words == result.words  # cached
    plain = clip_timing(settings, aligner=None, embedder=None, **{**args, "revision": 2})
    assert plain.approximate and "WhisperX isn't installed" in plain.notes[0]


@pytest.mark.skipif(
    shutil.which("say") is None
    or not (
        Path.home() / ".cache/torch/hub/checkpoints/wav2vec2_fairseq_base_ls960_asr_ls960.pth"
    ).is_file(),
    reason="needs macOS `say` and the cached WhisperX English alignment model",
)
def test_real_whisperx_alignment_finds_a_known_pause(tmp_path, settings):
    pytest.importorskip("whisperx")
    from app.renderer import ffmpeg_path
    from app.transcription.align import WhisperXAligner

    audio = tmp_path / "pause.aiff"
    subprocess.run(
        ["say", "-o", str(audio), "Hello there [[slnc 1500]] general Kenobi"], check=True
    )
    # Deliberately poor word times: spread evenly over the 3.5 s line, ignoring the pause.
    segments = [
        {"words": [{"w": t, "s": 0.85 * i, "e": 0.85 * i + 0.8} for i, t in enumerate(
            ["Hello", "there", "general", "Kenobi"])]}
    ]  # fmt: skip
    result = clip_timing(
        settings, source=audio, source_digest=None, revision=1, segments=segments,
        language="en", start=0.0, end=3.5, ffmpeg=ffmpeg_path(),
        aligner=WhisperXAligner(), embedder=None,
    )  # fmt: skip
    there, general = result.words[1], result.words[2]
    assert result.method == "whisperx"
    assert general["start"] - there["end"] >= 1.2  # the 1.5 s pause was found
    assert all(0 <= (x["confidence"] or 0) <= 1 for x in result.words)


# ---------- API ----------


def first_clip(client, headers, project):
    return client.get(f"/v1/projects/{project}/clips", headers=headers).json()["clips"][0]


def test_smart_edit_drafts_a_first_version_and_saves_new_ones(
    client, headers, clock, database, settings
):
    project = ready(client, headers, clock)
    clip = first_clip(client, headers, project)
    created = client.post(
        f"/v1/projects/{project}/clips/{clip['id']}/smart-edits",
        headers=headers,
        json={"aggressiveness": "high"},
    ).json()
    assert created["status"] == "queued" and created["edl"] is None
    assert SmartEditRunner(database, settings, clock).run() == 1
    edit = client.get(f"/v1/smart-edits/{created['id']}", headers=headers).json()
    assert edit["status"] == "ready" and edit["version"] == 1, edit["error"]
    assert edit["timing"]["approximate"] and edit["words"]
    assert edit["edl"]["meta"]["author"] == "rules"

    data = edit["edl"]
    data["subtitles"]["preset"] = "creator-pop"
    saved = client.put(
        f"/v1/smart-edits/{edit['id']}/edl", headers=headers, json={"edl": data, "baseVersion": 1}
    )
    assert saved.status_code == 200, saved.text
    assert (
        saved.json()["version"] == 2 and saved.json()["edl"]["subtitles"]["preset"] == "creator-pop"
    )
    assert_error(
        client.put(
            f"/v1/smart-edits/{edit['id']}/edl",
            headers=headers,
            json={"edl": data, "baseVersion": 1},
        ),
        409,
        "EDIT_CONFLICT",
    )
    bad = {**data, "segments": [{"id": "s1", "start": 0, "end": 99999}]}
    assert_error(
        client.put(
            f"/v1/smart-edits/{edit['id']}/edl",
            headers=headers,
            json={"edl": bad, "baseVersion": 2},
        ),
        422,
        "INVALID_EDIT",
    )
    check = client.post(f"/v1/smart-edits/{edit['id']}/check", headers=headers, json={"edl": bad})
    assert check.json()["ok"] is False and "outside the source" in check.json()["errors"][0]
    versions = client.get(f"/v1/smart-edits/{edit['id']}/versions", headers=headers).json()
    assert [v["version"] for v in versions] == [2, 1] and versions[1]["author"] == "rules"
    restored = client.post(f"/v1/smart-edits/{edit['id']}/versions/1/restore", headers=headers)
    assert (
        restored.json()["version"] == 3
        and restored.json()["edl"]["subtitles"]["preset"] == "clean-bold"
    )
    assert len(rows(database, EditVersionRecord)) == 3


def test_smart_edits_are_private(client, headers, clock, database, settings):
    project = ready(client, headers, clock)
    clip = first_clip(client, headers, project)
    created = client.post(
        f"/v1/projects/{project}/clips/{clip['id']}/smart-edits", headers=headers, json={}
    ).json()
    other = login(client, "jon@example.com")
    assert_error(client.get(f"/v1/smart-edits/{created['id']}", headers=other), 404, "NOT_FOUND")
    assert_error(
        client.post(
            f"/v1/projects/{project}/clips/{clip['id']}/smart-edits", headers=other, json={}
        ),
        404,
        "NOT_FOUND",
    )


def with_pauses(database, project):
    """Shorten every word of the demo transcript to 40% so pauses follow each one."""
    from app.db_models import TranscriptRecord

    with database.transaction() as db:
        record = db.get(TranscriptRecord, project)
        segments = []
        for segment in record.segments:
            words = [
                {**x, "e": round(x["s"] + (x["e"] - x["s"]) * 0.4, 3)} for x in segment["words"]
            ]
            segments.append({**segment, "words": words})
        record.segments = segments


def test_a_brief_that_bans_edits_keeps_the_clip_whole(client, headers, clock, database, settings):
    project = ready(client, headers, clock)
    clip = first_clip(client, headers, project)
    with_pauses(database, project)
    campaign = client.post(
        "/v1/campaigns", headers=headers, json={"name": "No cuts", "allow_edits": False}
    ).json()
    assert campaign["allow_edits"] is False and campaign["allow_music"] is True
    client.post(
        f"/v1/campaigns/{campaign['id']}/sources", headers=headers, json={"projectId": project}
    )
    created = client.post(
        f"/v1/projects/{project}/clips/{clip['id']}/smart-edits",
        headers=headers,
        json={"aggressiveness": "high"},
    ).json()
    SmartEditRunner(database, settings, clock).run()
    edit = client.get(f"/v1/smart-edits/{created['id']}", headers=headers).json()
    assert edit["status"] == "ready" and len(edit["edl"]["segments"]) == 1
    assert any("bans edits" in f for f in edit["fixes"])
    assert len(edit["cuts"]) > 5  # the candidates are still listed for the creator


def test_a_failed_edit_can_be_retried(client, headers, clock, database, settings, monkeypatch):
    project = ready(client, headers, clock)
    clip = first_clip(client, headers, project)
    created = client.post(
        f"/v1/projects/{project}/clips/{clip['id']}/smart-edits", headers=headers, json={}
    ).json()

    def broken(*args, **kwargs):
        raise timing_module.TimingFailed("The clip's audio could not be decoded.")

    monkeypatch.setattr("app.smartedit.service.clip_timing", broken)
    SmartEditRunner(database, settings, clock).run()
    edit = client.get(f"/v1/smart-edits/{created['id']}", headers=headers).json()
    assert edit["status"] == "failed" and "could not be decoded" in edit["error"]
    monkeypatch.undo()
    assert (
        client.post(f"/v1/smart-edits/{created['id']}/retry", headers=headers).json()["status"]
        == "queued"
    )
    SmartEditRunner(database, settings, clock).run()
    assert rows(database, EditRecord)[0]["status"] == "ready"


def test_brief_extraction_only_turns_off_what_the_brief_bans():
    from app.campaigns.extract import to_draft

    data = {
        "name": "Acme",
        "allow_broll": False,
        "allow_stock": False,
        "found": ["name", "allow_broll"],
    }
    result = to_draft(data)
    assert result["draft"]["allow_broll"] is False
    assert result["draft"]["allow_stock"] is True  # not listed as found: stays allowed
    assert "allow_broll" in result["found"]
    assert not [f for f in result["missing"] if f.startswith("allow_")]
