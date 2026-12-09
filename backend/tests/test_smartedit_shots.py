"""Smart Edit phase 2: shots, face tracking, the compiler, AI drafts and rendering."""

import subprocess
from itertools import pairwise
from pathlib import Path

import av
import numpy as np
import pytest
from conftest import assert_error, ready, rows
from test_smartedit_core import WORDS, first_clip, sentence, with_pauses

from app.campaigns.db_models import ClipFingerprintRecord
from app.campaigns.fingerprint import near_duplicate
from app.db_models import AiUsageRecord, RenderRecord, UploadRecord
from app.renderer import ffmpeg_path
from app.smartedit.compile import FINAL, PREVIEW, build, crop_box
from app.smartedit.db_models import EditRecord
from app.smartedit.edl import EDL, Context, Framing, Meta, Segment, Shot, Source, validate
from app.smartedit.faces import Face, identities, sample_faces
from app.smartedit.llm_draft import draft_with_escalation, to_edl
from app.smartedit.render import caption_chunks, render_edl
from app.smartedit.service import SmartEditRunner
from app.smartedit.shots import PUNCH_ZOOM, mapping, plan_shots, quick_exchanges, turns

FIXTURES = Path(__file__).parent / "fixtures"


# ---------- a source whose brightness tells the second ----------


@pytest.fixture(scope="module")
def source(tmp_path_factory) -> Path:
    """30 s, 1920x1080 at 30 fps: brightness steps up every whole second (so frames
    identify their second), with a 440 Hz tone."""
    path = tmp_path_factory.mktemp("src") / "steps.mp4"
    subprocess.run(
        [
            ffmpeg_path(), "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=black:s=1920x1080:r=30:d=30",
            "-f", "lavfi", "-i", "sine=f=440:d=30:sample_rate=48000",
            "-vf", "geq=lum='7*floor(T)+20':cb=128:cr=128",
            "-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
    )  # fmt: skip
    return path


def lumas(path: Path) -> list[float]:
    with av.open(str(path)) as container:
        return [f.to_ndarray(format="gray").mean() for f in container.decode(video=0)]


@pytest.fixture(scope="module")
def reference(source) -> list[float]:
    """Brightness of each source second (sampled mid-second)."""
    frames = lumas(source)
    return [frames[k * 30 + 15] for k in range(30)]


def luma_seconds(path: Path, reference) -> list[int]:
    """The source second each output frame shows (nearest reference brightness)."""
    return [min(range(30), key=lambda k: abs(reference[k] - x)) for x in lumas(path)]


def audio_samples(path: Path) -> np.ndarray:
    with av.open(str(path)) as container:
        chunks = [f.to_ndarray().mean(axis=0) for f in container.decode(audio=0)]
    return np.concatenate(chunks)


def edl_for(*segments, shots=(), **meta) -> EDL:
    return EDL(
        source=Source(project_id="p", duration=30, width=1920, height=1080, fps=30),
        segments=[Segment(id=f"s{i}", start=a, end=b) for i, (a, b) in enumerate(segments, 1)],
        shots=list(shots),
        meta=Meta(**meta),
    )


def run(command):
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr[-1000:]


# ---------- compiler ----------


def test_jump_cuts_keep_picture_and_sound_in_sync(source, reference, tmp_path):
    edl = edl_for((1.0, 3.5), (5.0, 8.0), (9.5, 10.25))  # in a 30 s source
    out = tmp_path / "cuts.mp4"
    run(build(edl, str(source), str(out), PREVIEW, ffmpeg_path()))
    seconds = luma_seconds(out, reference)
    assert len(seconds) == round((2.5 + 3.0 + 0.75) * 30)  # exact frame count
    # The frame at each output time shows the right source second.
    assert seconds[0] == 1 and seconds[74] == 3  # 2.47 s -> source 3.47
    assert seconds[75] == 5 and seconds[164] == 7  # second segment starts at source 5
    assert seconds[165] == 9 and seconds[-1] == 10
    with av.open(str(out)) as container:
        audio = container.streams.audio[0]
        assert float(audio.duration * audio.time_base) == pytest.approx(6.25, abs=0.03)


def test_cuts_fade_the_audio_so_there_is_no_pop(source, tmp_path):
    out = tmp_path / "fade.mp4"
    run(build(edl_for((1.0, 3.0), (5.0, 7.0)), str(source), str(out), PREVIEW, ffmpeg_path()))
    samples = audio_samples(out)
    rate = 48000
    cut = 2 * rate  # the join between the two segments
    near = np.abs(samples[cut - 48 : cut + 48]).max()  # within 1 ms of the cut
    steady = np.abs(samples[rate : rate + 4800]).max()
    assert near < 0.25 * steady


def test_montage_opens_with_the_hook(source, reference, tmp_path):
    edl = edl_for((9.0, 11.0), (2.0, 4.0), montage=True)
    edl.segments[0].role = "hook"
    out = tmp_path / "montage.mp4"
    run(build(edl, str(source), str(out), PREVIEW, ffmpeg_path()))
    seconds = luma_seconds(out, reference)
    assert seconds[0] == 9 and seconds[60] == 2


def test_zoom_split_and_final_sizes(source, tmp_path):
    shots = [
        Shot(segment="s1", framing=Framing(target="face", cx=0.3)),
        Shot(segment="s1", at=1.0, framing=Framing(target="face", cx=0.3, zoom=PUNCH_ZOOM)),
        Shot(segment="s2", framing=Framing(target="split", cx=0.25, cx2=0.75, cy2=0.5)),
        Shot(segment="s2", at=1.0, framing=Framing(target="manual", cx=0.7, ease="smooth")),
    ]
    edl = edl_for((1.0, 3.0), (5.0, 7.0), shots=shots)
    out = tmp_path / "final.mp4"
    run(build(edl, str(source), str(out), FINAL, ffmpeg_path()))
    with av.open(str(out)) as container:
        stream = container.streams.video[0]
        assert (stream.width, stream.height) == (1080, 1920)
        assert stream.frames == 120


def test_crop_box_is_9_16_and_inside_the_frame():
    w, h, x, y = crop_box(1920, 1080, 1080 / 1920, 1.0, 0.99, 0.5)
    assert (w, h) == (606, 1080) and x == 1920 - 606 and y == 0
    zoomed = crop_box(1920, 1080, 1080 / 1920, PUNCH_ZOOM, 0.5, 0.5)
    assert zoomed[1] == 938 and abs(zoomed[0] / zoomed[1] - 9 / 16) < 0.01
    portrait = crop_box(1080, 1920, 1080 / 1920, 1.0, 0.5, 0.5)
    assert portrait == (1080, 1920, 0, 0)


def test_subtitles_follow_the_cuts():
    edl = edl_for((10.0, 11.0), (12.4, 14.0))
    edl.source.duration = 60
    chunks = caption_chunks(edl, WORDS)
    words = [w for c in chunks for w in c["words"]]
    assert "Um," not in [w["text"] for w in words]  # cut, and a filler
    most = next(w for w in words if w["text"] == "most")
    assert most["start"] == pytest.approx(1.0)  # 12.4 s in the source, 1.0 s in the edit


def test_render_burns_in_subtitles(source, tmp_path, settings):
    words = sentence([("Hello", 1.1, 1.5), ("there", 1.6, 2.0), ("friend.", 5.1, 5.6)])
    edl = edl_for((1.0, 2.2), (5.0, 6.0))
    out = tmp_path / "subs.mp4"
    seconds, snapshot = render_edl(settings, edl, words, source, out, PREVIEW)
    assert out.is_file() and seconds > 0
    assert [w["text"] for c in snapshot["chunks"] for w in c["words"]] == [
        "Hello",
        "there",
        "friend.",
    ]
    friend = next(w for c in snapshot["chunks"] for w in c["words"] if w["text"] == "friend.")
    assert friend["start"] == pytest.approx(1.3)  # 5.1 s source = 1.2 s first segment + 0.1


# ---------- faces ----------


class FakeDetector:
    key = "fake"

    def __init__(self, script):
        self.script, self.calls = script, 0

    def detect(self, frame):
        faces = self.script[self.calls % len(self.script)]
        self.calls += 1
        return [Face(*f) for f in faces]


def test_faces_are_grouped_into_people_and_mouths_measured():
    frames = []
    for i in range(10):
        frame = np.zeros((90, 160, 3), np.uint8)
        if i % 2:  # the left person's mouth area changes every other frame
            frame[40:55, 30:50] = 255
        frames.append((i / 5, frame))
    detector = FakeDetector([[(0.25, 0.4, 0.15, 0.3, 0.9), (0.75, 0.4, 0.15, 0.3, 0.9)]])
    samples = sample_faces(frames, detector)
    people = identities(samples)
    assert [p["id"] for p in people] == [0, 1] and people[0]["cx"] < people[1]["cx"]
    left = [f["motion"] for s in samples[1:] for f in s["faces"] if f["person"] == 0]
    right = [f["motion"] for s in samples[1:] for f in s["faces"] if f["person"] == 1]
    assert min(left) > max(right)


def test_yunet_finds_both_faces_in_a_real_photo(settings):
    from app.smartedit.faces import YUNET_FILE, YuNetDetector, models_dir

    model = models_dir(settings) / YUNET_FILE
    if not model.is_file():
        pytest.skip("YuNet model not downloaded (first Smart Edit downloads it)")
    import cv2

    faces = YuNetDetector(model).detect(cv2.imread(str(FIXTURES / "two_faces.jpg")))
    assert len(faces) == 2
    assert sorted(round(f.cx, 1) for f in faces) == [0.3, 0.7]


# ---------- shots ----------


def two_people(left_talks: list[tuple[float, float]], end=20.0):
    """Face samples at 5 fps: person 0 at x=0.3, person 1 at x=0.7; the one talking moves."""
    samples = []
    for i in range(int(end * 5)):
        t = i / 5
        talking_left = any(a <= t <= b for a, b in left_talks)
        samples.append(
            {
                "t": t,
                "faces": [
                    {
                        "cx": 0.3,
                        "cy": 0.4,
                        "w": 0.1,
                        "h": 0.2,
                        "person": 0,
                        "motion": 0.3 if talking_left else 0.01,
                    },
                    {
                        "cx": 0.7,
                        "cy": 0.45,
                        "w": 0.1,
                        "h": 0.2,
                        "person": 1,
                        "motion": 0.01 if talking_left else 0.3,
                    },
                ],
            }
        )
    return {
        "samples": samples,
        "people": [
            {"id": 0, "cx": 0.3, "cy": 0.4, "presence": 1},
            {"id": 1, "cx": 0.7, "cy": 0.45, "presence": 1},
        ],
    }


def spoken(spec):
    """[(speaker, start, end, n_words)] -> words spread evenly."""
    words = []
    for speaker, start, end, count in spec:
        step = (end - start) / count
        for k in range(count):
            words.append(
                {
                    "id": f"w{len(words)}",
                    "text": "word",
                    "start": round(start + k * step, 3),
                    "end": round(start + (k + 0.8) * step, 3),
                    "speaker": speaker,
                }
            )
    return words


def test_speakers_are_matched_to_the_faces_that_move():
    words = spoken([("A", 0, 4, 8), ("B", 4.5, 9, 8)])
    faces = two_people([(4.5, 9)])  # the LEFT face talks during B's turn
    assert mapping(words, faces["samples"], faces["people"]) == {"A": 1, "B": 0}


def test_shots_follow_the_speaker_and_punch_in():
    words = spoken([("A", 0, 4, 8), ("B", 4.5, 9, 8)])
    faces = two_people([(0, 4)])
    edl = edl_for((0.0, 9.0), platform="tiktok")
    edl.source.duration = 20
    shots = plan_shots(edl, words, faces)
    first, switch = shots[0], next(s for s in shots if s.framing.speaker == "B")
    assert first.framing.target == "speaker" and first.framing.cx == pytest.approx(0.3)
    assert switch.framing.cx == pytest.approx(0.7) and switch.at == pytest.approx(4.5)
    zooms = [s.framing.zoom for s in shots]
    assert PUNCH_ZOOM in zooms and 1.0 in zooms
    assert all(b.at - a.at >= 0.8 for a, b in pairwise(shots))
    longest = max(b.at - a.at for a, b in pairwise(shots))
    assert longest <= 2.0 * 1.5 + 0.5  # pacing target for TikTok is 2 s
    assert validate(
        edl.model_copy(update={"shots": shots}), Context(source_duration=20, words=words)
    ).ok


def test_quick_back_and_forth_becomes_a_split_screen():
    words = spoken(
        [("A", 0, 3, 6)] + [("B" if i % 2 else "A", 3 + i, 3.9 + i, 2) for i in range(4)]
    )
    runs = turns(words, 0, 7)
    assert quick_exchanges(runs) == [(4.0, 6.81)]  # A's first short turn joins her long one
    faces = two_people([(0, 3), (3, 3.9), (5, 5.9)])
    edl = edl_for((0.0, 7.0))
    edl.source.duration = 20
    shots = plan_shots(edl, words, faces)
    split = [s for s in shots if s.framing.target == "split"]
    assert split and split[0].framing.cx2 is not None
    edl.meta.split_screen = False
    assert not [s for s in plan_shots(edl, words, faces) if s.framing.target == "split"]


def test_without_faces_shots_stay_centred():
    edl = edl_for((10.0, 14.0))
    edl.source.duration = 60
    shots = plan_shots(edl, WORDS, None)
    assert {s.framing.target for s in shots} == {"center"}


# ---------- fingerprints of multi-stretch edits ----------


def test_fingerprints_compare_every_stretch():
    def fp(project, *ranges):
        return ClipFingerprintRecord(
            render_id="r", user_id="u", project_id=project,
            source_start=min(a for a, _ in ranges), source_end=max(b for _, b in ranges),
            source_ranges=[list(r) for r in ranges], hashes=[], created_at=0,
        )  # fmt: skip

    edit = fp("p", (10, 20), (40, 50))
    assert near_duplicate(edit, fp("p", (10, 20), (40, 50)))
    assert not near_duplicate(edit, fp("p", (20, 40)))  # the gap between them
    assert near_duplicate(edit, fp("p", (9, 21)))  # a plain clip of the first stretch
    plain = ClipFingerprintRecord(
        render_id="r",
        user_id="u",
        project_id="p",
        source_start=10,
        source_end=20,
        hashes=[],
        created_at=0,
    )
    assert near_duplicate(plain, fp("p", (10, 20)))


# ---------- AI drafts ----------


class ScriptedModel:
    def __init__(self, *answers, name="cheap"):
        self.answers, self.model, self.calls = list(answers), name, 0

    def complete(self, system, cached, variable, schema):
        self.calls += 1
        self.last = variable
        return self.answers.pop(0)


def base():
    return {
        "source": {"project_id": "prj_1", "duration": 60, "width": 1920, "height": 1080, "fps": 30},
        "platform": "any",
    }


def test_ai_answer_becomes_a_montage_edl():
    answer = {
        "hook": {"from": "w8", "to": "w9"},
        "keep": [{"from": "w0", "to": "w7"}],
        "emphasis": ["w9", "nope"],
        "notes": "Payoff first.",
    }
    edl, problems = to_edl(answer, WORDS, base(), "medium")
    assert not problems and edl.meta.montage and edl.segments[0].role == "hook"
    assert edl.subtitles.emphasis == ["w9"] and edl.meta.author == "ai"
    ctx = Context(source_duration=60, words=WORDS)
    assert validate(edl, ctx).ok


def test_rejected_drafts_retry_then_escalate():
    bad = {"hook": None, "keep": [{"from": "w9", "to": "w0"}], "emphasis": [], "notes": ""}
    good = {"hook": None, "keep": [{"from": "w0", "to": "w9"}], "emphasis": [], "notes": "ok"}
    cheap, strong = ScriptedModel(bad, bad), ScriptedModel(good, name="strong")
    ctx = Context(source_duration=60, words=WORDS)
    result, name, used = draft_with_escalation([cheap, strong], WORDS, [], ctx, base(), "light")
    assert result.ok and name == "strong" and cheap.calls == 2 and len(used) == 2
    assert "rejected" in cheap.last  # the retry told the model what was wrong


# ---------- API: drafting and rendering ----------


def real_source(database, settings, project, source):
    """Swap the placeholder upload bytes for the real test video."""
    with database.transaction() as db:
        upload = db.query(UploadRecord).filter_by(projectId=project).one()
        path = settings.media_dir / "sources" / upload.storedName
    path.write_bytes(source.read_bytes())


def start(client, headers, project, **body):
    clip = first_clip(client, headers, project)
    return client.post(
        f"/v1/projects/{project}/clips/{clip['id']}/smart-edits", headers=headers, json=body
    ).json()


def test_ai_draft_costs_one_action_and_records_tokens(client, headers, clock, database, settings):
    project = ready(client, headers, clock)
    created = start(client, headers, project, draft="ai")
    words = client.get(f"/v1/smart-edits/{created['id']}", headers=headers).json()["words"]
    assert words == []  # not prepared yet
    charged = [r for r in rows(database, AiUsageRecord) if r["kind"] == "smart_edit_draft"]
    assert len(charged) == 1 and charged[0]["counted"]

    def models():
        class Usage:
            calls, input_tokens, output_tokens, cost = 1, 900, 120, 0.0015
            cache_read_tokens = cache_write_tokens = 0
            models = frozenset({"claude-haiku-5-5"})

        model = ScriptedModel(
            {
                "hook": None,
                "keep": [{"from": "w0", "to": "w20"}],
                "emphasis": ["w3"],
                "notes": "Tight.",
            }
        )
        model.usage = Usage()
        return [model]

    SmartEditRunner(database, settings, clock, models=models).run()
    edit = client.get(f"/v1/smart-edits/{created['id']}", headers=headers).json()
    assert edit["status"] == "ready" and edit["edl"]["meta"]["author"] == "ai", edit
    assert edit["edl"]["subtitles"]["emphasis"] == ["w3"]
    tokens = [
        r
        for r in rows(database, AiUsageRecord)
        if r["kind"] == "smart_edit_draft" and not r["counted"]
    ]
    assert tokens and tokens[0]["inputTokens"] == 900


def test_unavailable_ai_falls_back_to_rules(client, headers, clock, database, settings):
    from app.llm import LLMUnavailable

    class Down:
        model = "down"

        def complete(self, *args, **kwargs):
            raise LLMUnavailable("Claude API rate limit reached; retry later.")

    project = ready(client, headers, clock)
    created = start(client, headers, project, draft="ai")
    SmartEditRunner(database, settings, clock, models=lambda: [Down()]).run()
    edit = client.get(f"/v1/smart-edits/{created['id']}", headers=headers).json()
    assert edit["edl"]["meta"]["author"] == "rules"
    assert any("rate limit" in f for f in edit["fixes"])


def test_redraft_changes_settings_and_adds_a_version(client, headers, clock, database, settings):
    project = ready(client, headers, clock)
    with_pauses(database, project)
    created = start(client, headers, project, draft="rules", aggressiveness="light")
    runner = SmartEditRunner(database, settings, clock)
    runner.run()
    first = client.get(f"/v1/smart-edits/{created['id']}", headers=headers).json()
    again = client.post(
        f"/v1/smart-edits/{created['id']}/redraft",
        headers=headers,
        json={"aggressiveness": "high", "shotSeconds": 2},
    ).json()
    assert again["status"] == "queued" and again["shotSeconds"] == 2
    runner.run()
    second = client.get(f"/v1/smart-edits/{created['id']}", headers=headers).json()
    assert second["version"] == 2 and len(second["edl"]["segments"]) > len(first["edl"]["segments"])
    assert second["edl"]["meta"]["shot_seconds"] == 2


def test_preview_and_final_renders(client, headers, clock, database, settings, source):
    project = ready(client, headers, clock, durationSec=30)
    real_source(database, settings, project, source)
    created = start(client, headers, project, draft="rules")
    runner = SmartEditRunner(database, settings, clock)
    runner.run()
    edit = client.get(f"/v1/smart-edits/{created['id']}", headers=headers).json()
    assert edit["status"] == "ready", edit["error"]

    queued = client.post(
        f"/v1/smart-edits/{edit['id']}/render", headers=headers, json={"quality": "preview"}
    )
    assert queued.json()["render"]["status"] == "queued"
    assert_error(
        client.post(f"/v1/smart-edits/{edit['id']}/render", headers=headers, json={}),
        409,
        "INVALID_STATE",
    )
    runner.run()
    edit = client.get(f"/v1/smart-edits/{edit['id']}", headers=headers).json()
    assert edit["render"]["status"] == "done", edit["render"]["error"]
    url = edit["render"]["previewUrl"]
    video = client.get(url)
    assert video.status_code == 200 and video.content[4:8] == b"ftyp"
    assert client.get(url.replace("signature=", "signature=0")).status_code == 401
    assert not rows(database, RenderRecord)  # a preview is not a render

    client.post(f"/v1/smart-edits/{edit['id']}/render", headers=headers, json={"quality": "final"})
    runner.run()
    edit = client.get(f"/v1/smart-edits/{edit['id']}", headers=headers).json()
    assert edit["render"]["status"] == "done", edit["render"]["error"]
    (render,) = rows(database, RenderRecord)
    assert render["editId"] == edit["id"] and render["framing"] == "smart"
    (fingerprint,) = rows(database, ClipFingerprintRecord)
    assert fingerprint["source_ranges"] == [[s["start"], s["end"]] for s in edit["edl"]["segments"]]
    assert fingerprint["hashes"]


def test_a_brief_change_blocks_the_final_render(client, headers, clock, database, settings, source):
    project = ready(client, headers, clock, durationSec=30)
    real_source(database, settings, project, source)
    with_pauses(database, project)
    created = start(client, headers, project, draft="rules", aggressiveness="high")
    SmartEditRunner(database, settings, clock).run()
    edit = client.get(f"/v1/smart-edits/{created['id']}", headers=headers).json()
    assert len(edit["edl"]["segments"]) > 1
    campaign = client.post(
        "/v1/campaigns", headers=headers, json={"name": "No cuts", "allow_edits": False}
    ).json()
    client.post(
        f"/v1/campaigns/{campaign['id']}/sources", headers=headers, json={"projectId": project}
    )
    response = client.post(
        f"/v1/smart-edits/{edit['id']}/render", headers=headers, json={"quality": "final"}
    )
    assert_error(response, 422, "INVALID_EDIT")
    assert "bans edits" in response.json()["error"]["message"]
    assert rows(database, EditRecord)[0]["render_status"] is None


def test_without_mouth_movement_speakers_map_left_to_right():
    words = spoken([("A", 0, 4, 8), ("B", 4.5, 9, 8)])
    faces = two_people([])
    for sample in faces["samples"]:
        for face in sample["faces"]:
            face["motion"] = 0.0  # a still image
    assert mapping(words, faces["samples"], faces["people"]) == {"A": 0, "B": 1}


def test_a_clips_smart_edits_are_listed_newest_first(client, headers, clock, database, settings):
    project = ready(client, headers, clock)
    clip = first_clip(client, headers, project)
    first = start(client, headers, project, draft="rules")
    clock.advance(1)
    second = start(client, headers, project, draft="rules")
    listed = client.get(
        f"/v1/projects/{project}/clips/{clip['id']}/smart-edits", headers=headers
    ).json()
    assert [e["id"] for e in listed] == [second["id"], first["id"]]


def test_deleting_the_project_removes_its_smart_edits_and_previews(
    client, headers, clock, database, settings, source
):
    project = ready(client, headers, clock, durationSec=30)
    real_source(database, settings, project, source)
    created = start(client, headers, project, draft="rules")
    runner = SmartEditRunner(database, settings, clock)
    runner.run()
    client.post(
        f"/v1/smart-edits/{created['id']}/render", headers=headers, json={"quality": "preview"}
    )
    runner.run()
    previews = list((settings.media_dir / "smartedit-previews").glob("*.mp4"))
    assert len(previews) == 1
    assert client.delete(f"/v1/projects/{project}", headers=headers).status_code in (200, 204)
    assert not previews[0].exists()
    assert rows(database, EditRecord) == []
