"""Smart Edit phase 4: animated subtitles synced to speech."""

import json
import re
import subprocess

import av
import numpy as np
import pytest
from test_smartedit_shots import source  # noqa: F401

from app.captions.presets import FONTS_DIR
from app.renderer import caption_workdir, ffmpeg_path
from app.smartedit import styles as styles_module
from app.smartedit.compile import PREVIEW
from app.smartedit.compile import build as build_command
from app.smartedit.edl import EDL, Framing, Meta, Overlay, Segment, Shot, Source, Subtitles
from app.smartedit.layout import CANVAS, SAFE_ZONES, Rect, clamp_y, face_rects, place
from app.smartedit.styles import get_style, load_folder, styles
from app.smartedit.subtitles import build, chunks_for

WORDS = [
    {"id": f"w{i}", "text": t, "start": round(1.2 + i * 0.4, 3), "end": round(1.5 + i * 0.4, 3)}
    for i, t in enumerate(["Most", "people", "never", "check", "the", "numbers", "again"])
]


def edl(*segments, **subtitles):
    return EDL(
        source=Source(project_id="p", duration=30, width=1920, height=1080, fps=30),
        segments=[Segment(id=f"s{i}", start=a, end=b) for i, (a, b) in enumerate(segments, 1)],
        subtitles=Subtitles(**subtitles),
        meta=Meta(platform="any"),
    )


def events(ass: str) -> list[tuple[float, float, str]]:
    found = []
    for line in ass.splitlines():
        match = re.match(
            r"Dialogue: \d,(\d+):(\d\d):(\d\d\.\d\d),(\d+):(\d\d):(\d\d\.\d\d),Sub,,0,0,0,,(.*)",
            line,
        )
        if match:
            h1, m1, s1, h2, m2, s2, text = match.groups()
            found.append(
                (
                    int(h1) * 3600 + int(m1) * 60 + float(s1),
                    int(h2) * 3600 + int(m2) * 60 + float(s2),
                    text,
                )
            )
    return found


# ---------- styles ----------


def test_eight_json_styles_load_including_five_new_ones():
    loaded = styles()
    assert {"bold-karaoke", "minimal", "boxed", "outline-pop", "two-tone"} <= set(loaded)
    assert {"clean-bold", "creator-pop", "minimal-highlight"} <= set(
        loaded
    )  # old edits keep working
    assert get_style("nope").id == "clean-bold"


def test_new_styles_are_added_with_a_json_file(tmp_path, monkeypatch):
    (tmp_path / "neon.json").write_text(
        json.dumps(
            {
                "id": "neon", "label": "Neon", "description": "Pink glow.",
                "font_file": "Montserrat-Black.ttf", "font_name": "Montserrat Black", "font_size": 110,
                "text_color": "#FFFFFF", "active_color": "#FF2BD6", "outline_color": "#2B0033", "outline": 6,
            }
        )
    )  # fmt: skip
    (tmp_path / "broken.json").write_text(json.dumps({"id": "broken", "font_file": "Comic.ttf"}))
    assert set(load_folder(tmp_path)) == {"neon"}  # the broken file is skipped, not fatal
    styles_module.load.cache_clear()
    monkeypatch.setenv("SUBTITLE_PRESETS_DIR", str(tmp_path))
    try:
        assert "neon" in styles() and "clean-bold" in styles()
    finally:
        monkeypatch.delenv("SUBTITLE_PRESETS_DIR")
        styles_module.load.cache_clear()


# ---------- the ASS document ----------


def test_one_to_three_words_per_line_and_each_word_starts_on_time():
    for per_line in (1, 2, 3):
        chunks = chunks_for(
            edl((1.0, 4.0), words_per_line=per_line), WORDS, get_style("clean-bold")
        )
        assert max(len(c["words"]) for c in chunks) <= per_line
    ass, _, _ = build(edl((1.0, 4.0), words_per_line=3), WORDS)
    starts = [round(e[0], 2) for e in events(ass)]
    expected = [round(w["start"] - 1.0, 2) for w in WORDS if w["end"] <= 4.0]
    assert starts == expected  # one event per word, at its aligned start (output time)
    bold = chunks_for(
        edl((1.0, 4.0), words_per_line=3, preset="bold-karaoke"), WORDS, get_style("bold-karaoke")
    )
    assert max(len(c["words"]) for c in bold) <= 2  # the style caps it


def test_words_are_retimed_through_jump_cuts():
    # Keep 1.0-2.0 and 2.4-4.0: "people" (1.6-1.9) stays, "never" (2.0-2.3) is cut.
    _, snapshot, _ = build(edl((1.0, 2.0), (2.4, 4.0)), WORDS)
    texts = [w["text"] for c in snapshot["chunks"] for w in c["words"]]
    assert "never" not in texts
    check = next(w for c in snapshot["chunks"] for w in c["words"] if w["text"] == "check")
    assert check["start"] == pytest.approx(1.0 + (2.4 - 2.4))  # 2.4 s source -> 1.0 s output


def test_emphasis_emoji_fill_and_box():
    ass, _, _ = build(edl((1.0, 4.0), preset="bold-karaoke", emphasis=["w5"]), WORDS)
    assert "\\1c&H4D4DFF&" in ass  # bold-karaoke's emphasis red (#FF4D4D as BGR)
    assert "Noto Emoji" not in ass
    with_emoji = build(edl((1.0, 4.0), emoji_enabled=True, emoji={"w3": "🔥"}), WORDS)[0]
    assert "{\\fnNoto Emoji" in with_emoji and "🔥" in with_emoji
    off = build(edl((1.0, 4.0), emoji={"w3": "🔥"}), WORDS)[0]
    assert "🔥" not in off  # emoji are off by default
    two_tone = events(build(edl((1.0, 4.0), preset="two-tone", words_per_line=3), WORDS)[0])
    third = two_tone[2][2]  # third word active: the first two are already filled cyan
    assert third.count("\\1c&HFFE134&") == 3
    boxed = build(edl((1.0, 4.0), preset="boxed"), WORDS)[0]
    style = next(line for line in boxed.splitlines() if line.startswith("Style: Sub"))
    assert style.split(",")[15] == "3"  # BorderStyle 3: an opaque box


# ---------- placement ----------


def test_text_stays_inside_every_platforms_safe_zone():
    for platform, zone in SAFE_ZONES.items():
        for wanted in (0, 900, 1900):
            y = clamp_y(wanted, 300, platform)
            assert zone["top"] + 150 <= y <= CANVAS[1] - zone["bottom"] - 150


def test_captions_move_up_off_a_face_and_down_off_an_inset():
    face_low = [Rect(340, 1150, 740, 1450)]
    y, clear = place(1286, "auto", 700, 200, "any", face_low)
    assert clear and y < 900  # moved high
    inset_top = [Rect(530, 270, 1030, 700)]
    y, clear = place(1286, "auto", 700, 200, "any", inset_top)
    assert clear and y == pytest.approx(1286)  # the preferred low spot is already clear
    y, clear = place(1286, "low", 700, 200, "any", face_low)
    assert not clear and y == pytest.approx(1286)  # an explicit position is respected


def test_faces_are_mapped_through_the_shot_crop():
    clip = edl((1.0, 4.0))
    clip.shots = [Shot(segment="s1", framing=Framing(target="face", cx=0.3, cy=0.5))]
    faces = {"samples": [{"t": 2.0, "faces": [{"cx": 0.3, "cy": 0.75, "w": 0.08, "h": 0.15}]}]}
    (rect,) = face_rects(clip, faces, 0.5, 1.5)
    assert (rect.x0 + rect.x1) / 2 == pytest.approx(540, abs=2)  # centred: the crop follows it
    assert (rect.y0 + rect.y1) / 2 == pytest.approx(1440, abs=4)
    assert face_rects(clip, faces, 2.5, 3.0) == []  # not on screen then


def test_auto_placement_avoids_a_tracked_face_and_an_inset():
    clip = edl((1.0, 4.0))
    clip.shots = [Shot(segment="s1", framing=Framing(target="face", cx=0.5, cy=0.5))]
    faces = {
        "samples": [
            {"t": 1.0 + k / 5, "faces": [{"cx": 0.5, "cy": 0.72, "w": 0.1, "h": 0.2}]}
            for k in range(15)
        ]
    }
    _, snapshot, notes = build(clip, WORDS, faces=faces)
    assert all(p["y"] < 900 for p in snapshot["placement"]) and not notes
    clip.overlays = [
        Overlay(id="o1", asset_id="a", style="pip", position="top_right", start=0, end=3)
    ]
    _, snapshot, _ = build(clip, WORDS, faces=faces, sizes={"a": (1600, 900)})
    assert all(320 <= p["y"] for p in snapshot["placement"])  # never under the top inset


# ---------- ±50 ms sync on a real render ----------


def highlight_changes(path, band) -> list[float]:
    """Times of frames where the yellow (spoken-word) area in the caption band changes."""
    times, previous = [], None
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        rate = float(stream.average_rate)
        for index, frame in enumerate(container.decode(video=0)):
            rgb = frame.to_ndarray(format="rgb24")[band[0] : band[1]]
            yellow = (rgb[..., 0] > 180) & (rgb[..., 1] > 170) & (rgb[..., 2] < 90)
            columns = np.nonzero(yellow.any(axis=0))[0]
            state = (int(columns.min()) // 8, int(columns.max()) // 8) if columns.size else None
            if state != previous:
                times.append(index / rate)
            previous = state
    return times


def test_each_word_lights_up_within_50_ms_of_its_aligned_time(source, tmp_path):  # noqa: F811
    words = [
        {"id": f"w{i}", "text": t, "start": s, "end": e}
        for i, (t, s, e) in enumerate(
            [("Stop", 1.13, 1.46), ("wasting", 1.52, 1.97), ("money", 2.04, 2.41),
             ("on", 5.27, 5.39), ("bad", 5.46, 5.78), ("ads", 5.86, 6.31)]
        )
    ]  # fmt: skip
    clip = edl((1.0, 2.6), (5.1, 6.6), words_per_line=3, placement="low")
    ass, snapshot, _ = build(clip, words)
    work, ass_filter = caption_workdir(tmp_path, ass, FONTS_DIR)
    out = tmp_path / "sync.mp4"
    command = build_command(
        clip, str(source), str(out), PREVIEW, ffmpeg_path(need_subtitles=True), ass_filter
    )
    result = subprocess.run(command, capture_output=True, text=True, check=False, cwd=work.name)
    work.cleanup()
    assert result.returncode == 0, result.stderr[-800:]
    y = snapshot["placement"][0]["y"] * PREVIEW.height / CANVAS[1]
    changes = highlight_changes(out, (int(y - 60), int(y + 60)))
    expected = [w["start"] for c in snapshot["chunks"] for w in c["words"]]  # output time
    assert len(expected) == 6
    errors = []
    for start in expected:
        nearest = min(changes, key=lambda t: abs(t - start))
        errors.append(round((nearest - start) * 1000))
        assert abs(nearest - start) <= 0.050, (start, nearest, changes)
    print("sync errors (ms):", errors, "changes:", [round(c, 3) for c in changes])


def test_ai_drafts_can_suggest_emoji_for_key_words():
    from test_smartedit_core import WORDS as SOURCE_WORDS
    from test_smartedit_shots import base

    from app.smartedit.llm_draft import to_edl

    answer = {
        "hook": None, "keep": [{"from": "w0", "to": "w9"}], "emphasis": ["w9"], "notes": "",
        "emoji": [{"id": "w9", "emoji": "📈"}, {"id": "w404", "emoji": "x"}, {"id": "w3", "emoji": " "}],
    }  # fmt: skip
    clip, problems = to_edl(answer, SOURCE_WORDS, base(), "light")
    assert not problems and clip.subtitles.emoji == {"w9": "📈"}
    assert clip.subtitles.emoji_enabled is False  # suggested, but off until the creator turns it on
