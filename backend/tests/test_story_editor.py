"""The light scene editor: edits, trim, images, presets, previews, regenerate and undo.

Everything runs through the API and the real worker with demo voices and pictures,
and real FFmpeg renders. "Rendered" and "cached" below come from the final render's
record of which scene clips it had to encode and which it reused.
"""

# ruff: noqa: F811  (the ai_studio fixture is imported, then requested by name)
import json
import re
import subprocess
from dataclasses import replace

import pytest
from conftest import assert_error, record, rows
from test_contract import check
from test_story_images import ai_studio, render_ai, voiced  # noqa: F401 (fixture)
from test_story_render import FFMPEG, probe, tone_file

from app.db_models import RenderRecord, StoryRecord
from app.story import pipeline, presets
from app.story.pipeline import FINAL, OUTRO, Picture, assemble, outro_frames, plan_scene
from app.story.presets import PresetError, parse_styles, parse_voices
from app.story.scenes import defaults
from app.story.visuals import FPS

CLOCK = None


@pytest.fixture(autouse=True)
def moving_clock(clock):
    """Renders and previews are rate limited per minute: let time pass between them."""
    global CLOCK
    CLOCK = clock


def get(client, headers, story):
    return client.get(f"/v1/stories/{story['id']}", headers=headers).json()


def scene_patch(client, headers, story, scene_id, **fields):
    return client.patch(
        f"/v1/stories/{story['id']}/scenes/{scene_id}",
        headers=headers,
        json={"revision": story["revision"], **fields},
    )


def settings_patch(client, headers, story, **fields):
    return client.patch(
        f"/v1/stories/{story['id']}/settings",
        headers=headers,
        json={"revision": story["revision"], **fields},
    )


def render(client, headers, story, worker, **body):
    """Render with AI pictures and wait for the worker; returns the story."""
    CLOCK.advance(61)
    response = render_ai(client, headers, get(client, headers, story), **body)
    assert response.status_code == 200, response.text
    assert worker.run_once()
    done = get(client, headers, story)
    assert done["status"] == "rendered", done["renderJob"]
    return done


def assembly(database, story):
    return record(database, StoryRecord, story["id"])["document"]["lastAssembly"]


def ids(story):
    return [scene["id"] for scene in story["script"]["scenes"]]


def info(story, scene_id):
    return next(s for s in story["scenes"] if s["id"] == scene_id)


def caption_words(database, story):
    render = record(database, RenderRecord, story["lastRenderId"])
    return [w["text"] for chunk in render["captions"]["chunks"] for w in chunk["words"]]


def png(tmp_path, name="photo.png", size="400x600"):
    path = tmp_path / name
    command = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi"]
    command += ["-i", f"testsrc2=s={size}", "-frames:v", "1", str(path)]
    subprocess.run(command, check=True)
    return path.read_bytes()


def upload(client, headers, story, data, mime="image/png", **params):
    query = {"licence": "own", "rightsConfirmed": "true", "filename": "photo.png", **params}
    return client.post(
        f"/v1/stories/{story['id']}/images",
        headers={**headers, "content-type": mime},
        params=query,
        content=data,
    )


# ---------- per-scene caching: edit and reorder ----------


def test_editing_a_scene_rerenders_only_it_and_reordering_rerenders_nothing(
    client, headers, ai_studio, database
):
    _llm, worker, images = ai_studio
    story = voiced(client, headers, ai_studio)
    spoken = worker.providers["demo"].spoken
    first = render(client, headers, story, worker)
    order = ids(first)
    assert assembly(database, first) == {"rendered": order, "cached": []}
    drawn, said = len(images["demo"].drawn), len(spoken)

    # Nothing changed: every clip comes from the cache.
    again = render(client, headers, first, worker)
    assert assembly(database, again) == {"rendered": [], "cached": order}

    # Edit one scene's narration: its voice is out of date, the others are not.
    edited = scene_patch(client, headers, again, order[1], narration="A brand new line here.")
    edited = check(edited, "/v1/stories/{id}/scenes/{scene_id}", "patch")
    assert [s["voice"] for s in edited["scenes"]] == [
        "stale" if s["id"] == order[1] else "ready" for s in edited["scenes"]
    ]
    assert_error(render_ai(client, headers, edited), 409, "VOICE_STALE")
    done = render(client, headers, edited, worker, voiceStale=True)
    assert assembly(database, done) == {
        "rendered": [order[1]],
        "cached": [i for i in order if i != order[1]],
    }
    assert len(spoken) == said + 1 and spoken[-1] == "A brand new line here."
    assert len(images["demo"].drawn) == drawn  # narration doesn't change a picture

    # Reorder: no clip is encoded again and nothing is re-spoken or redrawn.
    reordered = check(
        client.put(
            f"/v1/stories/{story['id']}/scene-order",
            headers=headers,
            json={"revision": done["revision"], "order": order[::-1]},
        ),
        "/v1/stories/{id}/scene-order",
        "put",
    )
    assert ids(reordered) == order[::-1]
    final = render(client, headers, reordered, worker)
    assert assembly(database, final) == {"rendered": [], "cached": order[::-1]}
    assert len(spoken) == said + 1 and len(images["demo"].drawn) == drawn
    last_scene = final["script"]["scenes"][0]["narration"].split()[0]
    assert caption_words(database, final)[0] == last_scene  # captions follow the new order
    video = client.get(
        client.get(f"/v1/stories/{story['id']}/renders", headers=headers).json()["renders"][0][
            "url"
        ]
    )
    assert video.status_code == 200 and video.content[4:8] == b"ftyp"


def test_invalid_reorders_and_scene_list_edits(client, headers, ai_studio, database):
    _llm, worker, _images = ai_studio
    story = voiced(client, headers, ai_studio)
    order = ids(story)
    url = f"/v1/stories/{story['id']}/scene-order"
    for bad in (order[:-1], order + order[:1], [*order[:-1], 999]):
        response = client.put(
            url, headers=headers, json={"revision": story["revision"], "order": bad}
        )
        assert_error(response, 422, "INVALID_INPUT")

    copied = check(
        client.post(
            f"/v1/stories/{story['id']}/scenes/{order[0]}/duplicate",
            headers=headers,
            json={"revision": story["revision"]},
        ),
        "/v1/stories/{id}/scenes/{scene_id}/duplicate",
        "post",
    )
    new_id = max(order) + 1
    assert ids(copied) == [order[0], new_id, *order[1:]]
    assert copied["script"]["scenes"][1]["narration"] == copied["script"]["scenes"][0]["narration"]

    # Switched-off scenes are left out of the render; at least one must stay on.
    off = scene_patch(client, headers, copied, new_id, enabled=False).json()
    assert info(off, new_id)["id"] == new_id and off["script"]["scenes"][1]["enabled"] is False
    removed = client.delete(
        f"/v1/stories/{story['id']}/scenes/{new_id}",
        headers=headers,
        params={"revision": off["revision"]},
    )
    removed = check(removed, "/v1/stories/{id}/scenes/{scene_id}", "delete")
    assert ids(removed) == order
    current = removed
    for scene_id in order[:-1]:
        current = scene_patch(client, headers, current, scene_id, enabled=False).json()
    assert_error(
        scene_patch(client, headers, current, order[-1], enabled=False), 422, "INVALID_INPUT"
    )
    done = render(client, headers, current, worker)
    assert assembly(database, done)["rendered"] + assembly(database, done)["cached"] == [order[-1]]
    assert caption_words(database, done)[0] == done["script"]["scenes"][-1]["narration"].split()[0]
    assert_error(scene_patch(client, headers, done, 999, mood="calm"), 404, "NOT_FOUND")
    assert_error(scene_patch(client, headers, story, order[0], mood="calm"), 409, "STALE_REVISION")


def test_saving_the_whole_script_keeps_scene_ids_and_editor_fields(client, headers, ai_studio):
    story = voiced(client, headers, ai_studio)
    order = ids(story)
    story = scene_patch(client, headers, story, order[1], enabled=False, mood="cold").json()
    scenes = [dict(s) for s in story["script"]["scenes"]][::-1]  # reordered by the old editor
    scenes[0]["narration"] = "Rewritten in the script editor."
    saved = client.put(
        f"/v1/stories/{story['id']}/script",
        headers=headers,
        json={"revision": story["revision"], "script": {**story["script"], "scenes": scenes}},
    ).json()
    assert ids(saved) == order[::-1]
    kept = next(s for s in saved["script"]["scenes"] if s["id"] == order[1])
    assert kept["enabled"] is False and kept["mood"] == "cold"


# ---------- trim ----------


def test_trim_snaps_to_whole_words_and_rerenders_only_that_scene(
    client, headers, ai_studio, database
):
    _llm, worker, _images = ai_studio
    story = render(client, headers, voiced(client, headers, ai_studio), worker)
    scene_id = ids(story)[0]
    words = info(story, scene_id)["wordTimes"]
    assert len(words) >= 5 and all(w["kept"] for w in words)
    # Trim points in the middle of words 1 and 4: only words 2-3 are wholly inside.
    start = (words[1]["start"] + words[1]["end"]) / 2
    end = (words[4]["start"] + words[4]["end"]) / 2
    trimmed = scene_patch(client, headers, story, scene_id, trimStart=start, trimEnd=end).json()
    scene = info(trimmed, scene_id)
    assert [w["kept"] for w in scene["wordTimes"]][:6] == [False, False, True, True, False, False]
    assert scene["spokenSeconds"] < scene["speechSeconds"] and scene["voice"] == "ready"
    assert trimmed["totalSeconds"] < story["totalSeconds"]

    done = render(client, headers, trimmed, worker)  # no new voice: trim reuses the audio
    assert assembly(database, done)["rendered"] == [scene_id]
    spoken = caption_words(database, done)
    first_scene = [w["text"] for w in words]
    assert spoken[:2] == first_scene[2:4] and first_scene[0] not in spoken[:2]
    shorter = client.get(f"/v1/stories/{story['id']}/renders", headers=headers).json()["renders"]
    assert shorter[0]["durationSec"] < shorter[1]["durationSec"]

    # A trim that keeps no word is reported, and the render fails readably.
    empty = scene_patch(client, headers, done, scene_id, trimStart=0.0, trimEnd=0.01).json()
    assert info(empty, scene_id)["trimError"].startswith("That trim leaves no words")
    render_ai(client, headers, empty)
    worker.run_once()
    failed = get(client, headers, story)
    assert (
        failed["status"] == "render_failed" and failed["renderJob"]["error"]["code"] == "TRIM_EMPTY"
    )
    assert_error(
        scene_patch(client, headers, failed, scene_id, trimStart=2, trimEnd=1), 422, "INVALID_INPUT"
    )
    # New narration resets the trim: the old points referred to other words.
    rewritten = scene_patch(client, headers, failed, scene_id, narration="Fresh words now.").json()
    scene = rewritten["script"]["scenes"][0]
    assert (scene["trimStart"], scene["trimEnd"]) == (0.0, None)


# ---------- swapping a scene's image ----------


def test_swapping_an_image_keeps_its_source_and_licence(
    client, headers, ai_studio, database, tmp_path
):
    _llm, worker, images = ai_studio
    story = render(client, headers, voiced(client, headers, ai_studio), worker)
    order = ids(story)
    added = check(
        upload(
            client,
            headers,
            story,
            png(tmp_path),
            licence="cc-by",
            credit="Photo by Ana, CC BY 4.0",
            sourceUrl="https://example.com/photo",
        ),
        "/v1/stories/{id}/images",
        "post",
    )
    assert added["source"] == "upload" and added["licence"] == "cc-by"
    assert added["credit"] == "Photo by Ana, CC BY 4.0" and added["width"] == 400
    served = client.get(added["url"])
    assert served.status_code == 200 and served.content[:4] == b"\x89PNG"
    library = check(
        client.get(f"/v1/stories/{story['id']}/images", headers=headers),
        "/v1/stories/{id}/images",
        "get",
    )["images"]
    assert added["id"] in [item["id"] for item in library]
    # The AI pictures of the last render can be picked for another scene too.
    ai_items = [item for item in library if item["source"] == "ai"]
    assert len(ai_items) == len(order) and all(i["licence"] == "ai-generated" for i in ai_items)

    drawn = len(images["demo"].drawn)
    swapped = scene_patch(client, headers, story, order[1], image={"assetId": added["id"]}).json()
    scene = info(swapped, order[1])
    assert scene["image"]["credit"] == "Photo by Ana, CC BY 4.0"
    assert scene["thumbnailUrl"] and client.get(scene["thumbnailUrl"]).status_code == 200
    done = render(client, headers, swapped, worker)
    assert assembly(database, done)["rendered"] == [order[1]]
    assert len(images["demo"].drawn) == drawn

    adopted = scene_patch(client, headers, done, order[0], image={"assetId": ai_items[2]["id"]})
    adopted = adopted.json()
    asset = info(adopted, order[0])["image"]
    assert asset["source"] == "ai" and asset["licence"] == "ai-generated"
    assert asset["id"].startswith("img_")

    unknown = scene_patch(client, headers, adopted, order[0], image={"assetId": "img_nope"})
    assert_error(unknown, 422, "INVALID_INPUT")


@pytest.mark.parametrize(
    "case,params,mime,status,code",
    [
        ("no-rights", {"rightsConfirmed": "false"}, "image/png", 422, "RIGHTS_REQUIRED"),
        ("no-credit", {"licence": "licensed"}, "image/png", 422, "INVALID_INPUT"),
        ("bad-licence", {"licence": "found-online"}, "image/png", 422, "INVALID_INPUT"),
        ("bad-source", {"sourceUrl": "ftp://x"}, "image/png", 422, "INVALID_INPUT"),
        ("not-image", {}, "text/plain", 415, "UNSUPPORTED_MEDIA"),
        ("garbage", {}, "image/png", 415, "UNSUPPORTED_MEDIA"),
        ("tiny", {}, "image/png", 422, "IMAGE_TOO_SMALL"),
    ],
)
def test_image_uploads_are_checked(
    client, headers, ai_studio, tmp_path, case, params, mime, status, code
):
    story = voiced(client, headers, ai_studio)
    data = {"garbage": b"\x89PNG not really", "tiny": png(tmp_path, size="100x100")}.get(
        case, png(tmp_path)
    )
    assert_error(upload(client, headers, story, data, mime, **params), status, code)
    assert (
        check(
            client.get(f"/v1/stories/{story['id']}/images", headers=headers),
            "/v1/stories/{id}/images",
            "get",
        )["images"]
        == []
    )


def test_uploads_are_reencoded_without_metadata(client, headers, ai_studio, tmp_path):
    story = voiced(client, headers, ai_studio)
    source = tmp_path / "geo.jpg"
    command = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi"]
    command += ["-i", "testsrc2=s=3000x2000", "-frames:v", "1"]
    command += ["-metadata", "comment=gps 51.5,-0.1", str(source)]
    subprocess.run(command, check=True)
    added = upload(client, headers, story, source.read_bytes(), "image/jpeg").json()
    assert (added["width"], added["height"]) == (2160, 1440)  # long side capped
    stored = client.get(added["url"]).content
    assert stored[:4] == b"\x89PNG" and b"gps" not in stored


# ---------- the out-of-date voice flag ----------


def test_voice_goes_out_of_date_per_scene_and_is_never_reused(client, headers, ai_studio):
    story = voiced(client, headers, ai_studio)
    order = ids(story)
    assert {s["voice"] for s in story["scenes"]} == {"ready"}
    # The preset matching the voice already spoken (demo, low, 1.0) reuses the audio.
    same = settings_patch(client, headers, story, voicePreset="demo-low")
    same = check(same, "/v1/stories/{id}/settings", "patch")
    assert same["defaults"]["voicePreset"] == "demo-low"
    assert {s["voice"] for s in same["scenes"]} == {"ready"}
    # Another voice for one scene: only that scene needs speaking again.
    high = scene_patch(client, headers, same, order[2], voicePreset="demo-high").json()
    assert [s["voice"] for s in high["scenes"]] == [
        "stale" if s["id"] == order[2] else "ready" for s in high["scenes"]
    ]
    assert info(high, order[2])["voicePreset"] == "demo-high"
    # Changing the default voice makes every scene stale (none was spoken in it yet).
    everyone = settings_patch(client, headers, high, voicePreset="demo-high").json()
    assert {s["voice"] for s in everyone["scenes"]} == {"stale"}
    assert_error(
        settings_patch(client, headers, everyone, voicePreset="nope"), 422, "INVALID_INPUT"
    )
    assert_error(
        scene_patch(client, headers, everyone, order[0], stylePreset="nope"), 422, "INVALID_INPUT"
    )


# ---------- undo ----------


def test_undo_puts_back_the_previous_version_with_its_cached_outputs(
    client, headers, ai_studio, database
):
    _llm, worker, _images = ai_studio
    story = render(client, headers, voiced(client, headers, ai_studio), worker)
    scene_id = ids(story)[1]
    original = story["script"]["scenes"][1]["narration"]
    one = scene_patch(client, headers, story, scene_id, narration="First rewrite.").json()
    two = scene_patch(client, headers, one, scene_id, narration="Second rewrite.").json()
    assert info(two, scene_id)["undo"] == 2

    def undo(current):
        return client.post(
            f"/v1/stories/{story['id']}/scenes/{scene_id}/undo",
            headers=headers,
            json={"revision": current["revision"]},
        )

    back = check(undo(two), "/v1/stories/{id}/scenes/{scene_id}/undo", "post")
    assert back["script"]["scenes"][1]["narration"] == "First rewrite."
    back = undo(back).json()
    assert back["script"]["scenes"][1]["narration"] == original
    assert info(back, scene_id)["voice"] == "ready" and info(back, scene_id)["undo"] == 0
    assert_error(undo(back), 422, "NOTHING_TO_UNDO")
    done = render(client, headers, back, worker)  # the original's clip is still cached
    assert assembly(database, done)["rendered"] == []


# ---------- previews ----------


def test_scene_previews_run_in_the_background_and_never_lock_editing(client, headers, ai_studio):
    _llm, worker, images = ai_studio
    story = voiced(client, headers, ai_studio)
    order = ids(story)
    # Previews use the saved background: pick AI pictures, as the editor does.
    story = settings_patch(client, headers, story, background={"kind": "ai", "id": "demo"}).json()
    assert story["renderSettings"]["background"]["kind"] == "ai"
    queued = check(
        client.post(f"/v1/stories/{story['id']}/scenes/{order[0]}/preview", headers=headers),
        "/v1/stories/{id}/scenes/{scene_id}/preview",
        "post",
    )
    assert (
        queued["status"] == "previewing" and info(queued, order[0])["preview"]["state"] == "queued"
    )
    # Editing another scene while it waits is fine, and keeps the revision chain.
    edited = scene_patch(client, headers, queued, order[1], mood="calm")
    assert edited.status_code == 200 and edited.json()["status"] == "previewing"
    assert worker.run_once()
    ready = get(client, headers, story)
    assert ready["status"] == "voiced" and ready["revision"] == edited.json()["revision"]
    preview = info(ready, order[0])["preview"]
    assert preview["state"] == "ready"
    clip = client.get(preview["url"])
    assert clip.status_code == 200 and clip.headers["content-type"] == "video/mp4"
    assert info(ready, order[0])["thumbnailUrl"]  # the AI picture drawn for the preview
    assert len(images["demo"].drawn) == 1  # only that scene's picture

    # Editing the scene makes its preview out of date; "Preview all" joins every scene.
    stale = scene_patch(client, headers, ready, order[0], mood="tense").json()
    assert info(stale, order[0])["preview"]["state"] == "stale"
    all_queued = check(
        client.post(f"/v1/stories/{story['id']}/preview", headers=headers),
        "/v1/stories/{id}/preview",
        "post",
    )
    assert all_queued["preview"]["state"] == "queued"
    worker.run_once()
    whole = get(client, headers, story)
    assert whole["preview"]["state"] == "ready"
    joined = client.get(whole["preview"]["url"])
    assert joined.status_code == 200 and joined.content[4:8] == b"ftyp"
    forged = whole["preview"]["url"].replace("signature=", "signature=0")
    assert_error(client.get(forged), 401, "UNAUTHENTICATED")


def test_a_failing_preview_reports_on_its_scene(client, headers, ai_studio):
    _llm, worker, images = ai_studio
    story = voiced(client, headers, ai_studio)
    scene_id = ids(story)[0]
    settings_patch(client, headers, story, background={"kind": "ai", "id": "demo"})
    images["demo"].generate = lambda *a: (_ for _ in ()).throw(RuntimeError("boom"))
    client.post(f"/v1/stories/{story['id']}/scenes/{scene_id}/preview", headers=headers)
    assert worker.run_once()  # the picture fails: the error goes on the scene
    assert worker.run_once() and not worker.run_once()  # the queue is picked up again at once
    after = get(client, headers, story)
    assert after["status"] == "voiced"
    assert info(after, scene_id)["error"]["code"] == "PREVIEW_FAILED"


# ---------- regenerate one scene ----------


def test_regenerate_redoes_one_scene_and_undo_returns_to_the_old_take(
    client, headers, ai_studio, database
):
    _llm, worker, images = ai_studio
    story = render(client, headers, voiced(client, headers, ai_studio), worker)
    order = ids(story)
    spoken, drawn = len(worker.providers["demo"].spoken), len(images["demo"].drawn)
    again = check(
        client.post(
            f"/v1/stories/{story['id']}/scenes/{order[1]}/regenerate",
            headers=headers,
            json={"revision": story["revision"]},
        ),
        "/v1/stories/{id}/scenes/{scene_id}/regenerate",
        "post",
    )
    assert again["script"]["scenes"][1]["take"] == 1 and again["status"] == "previewing"
    worker.run_once()  # the preview speaks and draws only this scene
    assert len(worker.providers["demo"].spoken) == spoken + 1
    assert len(images["demo"].drawn) == drawn + 1
    done = render(client, headers, again, worker)
    assert assembly(database, done)["rendered"] == [order[1]]

    undone = client.post(
        f"/v1/stories/{story['id']}/scenes/{order[1]}/undo",
        headers=headers,
        json={"revision": done["revision"]},
    ).json()
    assert undone["script"]["scenes"][1]["take"] == 0
    final = render(client, headers, undone, worker)
    assert assembly(database, final)["rendered"] == []  # the old take is still cached


# ---------- presets and voice samples ----------


def test_presets_are_listed_from_json(client, headers, ai_studio):
    listed = check(client.get("/v1/story-presets", headers=headers), "/v1/story-presets", "get")
    voices = {v["id"]: v for v in listed["voices"]}
    assert voices["demo-low"]["available"] and not voices["warm-narrator"]["available"]
    assert voices["warm-narrator"]["reason"]
    assert {s["id"] for s in listed["styles"]} >= {"clean", "creator-pop", "still"}


def test_a_style_preset_changes_only_the_scenes_it_applies_to(client, headers, ai_studio, database):
    _llm, worker, _images = ai_studio
    story = render(client, headers, voiced(client, headers, ai_studio), worker)
    order = ids(story)
    styled = scene_patch(client, headers, story, order[0], stylePreset="still").json()
    done = render(client, headers, styled, worker)
    assert assembly(database, done)["rendered"] == [order[0]]
    everything = settings_patch(client, headers, done, stylePreset="creator-pop").json()
    final = render(client, headers, everything, worker)
    assert sorted(assembly(database, final)["rendered"]) == sorted(order[1:])


def test_preset_files_are_validated(monkeypatch, tmp_path):
    good = {"id": "x", "label": "X", "captionPreset": "clean-bold", "motion": "none"}
    assert parse_styles([good])["x"].captions().id == "clean-bold"
    warm = parse_styles([{**good, "activeColor": "#ffb020", "font": "Montserrat-Black.ttf"}])
    assert warm["x"].captions().active_color == "#FFB020"
    assert warm["x"].captions().font_name == "Montserrat Black"
    for bad in (
        {"captionPreset": "comic"},
        {"motion": "spin"},
        {"activeColor": "red"},
        {"font": "../etc/passwd"},
    ):
        with pytest.raises(PresetError):
            parse_styles([{**good, **bad}])
    with pytest.raises(PresetError):
        parse_voices([{"id": "v", "label": "V", "provider": "demo", "voice": "low", "speed": 9}])

    # STORY_PRESETS_DIR replaces the bundled files; duplicate ids are refused.
    (tmp_path / "styles.json").write_text(json.dumps({"styles": [good]}))
    monkeypatch.setenv("STORY_PRESETS_DIR", str(tmp_path))
    presets.style_presets.cache_clear()
    presets.voice_presets.cache_clear()
    try:
        assert list(presets.style_presets()) == ["x"]
        assert "warm-narrator" in presets.voice_presets()  # no custom file: bundled
        (tmp_path / "styles.json").write_text(json.dumps({"styles": [good, good]}))
        presets.style_presets.cache_clear()
        with pytest.raises(PresetError, match="unique"):
            presets.style_presets()
    finally:
        monkeypatch.delenv("STORY_PRESETS_DIR")
        presets.style_presets.cache_clear()
        presets.voice_presets.cache_clear()


def test_a_voice_sample_speaks_one_sentence(client, headers, ai_studio):
    _llm, worker, _images = ai_studio
    story = voiced(client, headers, ai_studio)
    scene_id = ids(story)[0]
    link = check(
        client.post(
            f"/v1/stories/{story['id']}/voice-sample",
            headers=headers,
            json={"preset": "demo-high", "sceneId": scene_id},
        ),
        "/v1/stories/{id}/voice-sample",
        "post",
    )
    sample = client.get(link["url"])
    assert sample.status_code == 200 and sample.content[:4] == b"RIFF"
    first = re.match(r".+?[.!?]", story["script"]["scenes"][0]["narration"]).group()
    assert worker.providers["demo"].spoken[-1] == first
    again = client.post(
        f"/v1/stories/{story['id']}/voice-sample",
        headers=headers,
        json={"preset": "demo-high", "sceneId": scene_id},
    )
    assert again.json()["url"] == link["url"]  # cached: nothing spoken twice
    assert worker.providers["demo"].spoken.count(first) == 1
    response = client.post(
        f"/v1/stories/{story['id']}/voice-sample", headers=headers, json={"preset": "nope"}
    )
    assert_error(response, 422, "INVALID_INPUT")


# ---------- the assembled file ----------


def test_the_short_joins_scene_clips_into_an_exact_1080x1920_h264_aac_file(settings, tmp_path):
    from app.story.tts.demo import DemoProvider
    from app.story.voice import VoiceRequest, speak_text

    clip = tmp_path / "one-second.mp4"
    command = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi"]
    command += ["-i", "testsrc2=s=640x360:d=1:r=30", "-pix_fmt", "yuv420p", str(clip)]
    subprocess.run(command, check=True)  # landscape, 1 s: cropped to 9:16 and looped
    voice_settings = replace(settings, whisper_align="")
    provider = DemoProvider(voice_settings)
    style = presets.style_presets()["clean"]
    plans = []
    for scene_id, text in enumerate(["The bottle was warm on the rocks.", "Inside, a note."], 1):
        pcm, meta, _hit = speak_text(
            provider, VoiceRequest("demo", "low", 1.0), text, {}, voice_settings, FFMPEG, None
        )
        scene = defaults({"id": scene_id, "narration": text, "visual_description": "", "mood": ""})
        picture = Picture("loop", clip, {"loop": "x"})
        plans.append(plan_scene(scene, pcm, meta, f"k{scene_id}", picture, style, True))
    music = tone_file(tmp_path / "bed.wav", 1, 220)  # shorter than the video: loops
    result = assemble(
        voice_settings, FFMPEG, plans, tmp_path / "short.mp4", title="Title", music=music
    )
    frames = sum(p.frames for p in plans) + round(OUTRO * FPS)
    assert result.duration == pytest.approx(frames / FPS, abs=0.001) and result.rendered == [1, 2]
    duration, details = probe(tmp_path / "short.mp4")
    assert duration == pytest.approx(frames / FPS, abs=0.05)
    assert re.search(r"Video: h264.*yuv420p.*1080x1920.*30 fps", details)
    assert re.search(r"Audio: aac.*48000 Hz, stereo", details)
    decoded = subprocess.run(
        [
            FFMPEG,
            "-hide_banner",
            "-i",
            str(tmp_path / "short.mp4"),
            "-map",
            "0:v",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=False,
    ).stderr
    assert int(re.findall(r"frame=\s*(\d+)", decoded)[-1]) == frames  # picture all the way
    assert "non monotonically" not in decoded
    words = [w["text"] for w in result.words]
    assert words[0] == "The" and words[-1] == "note."
    assert plans[0].key(FINAL) != plans[0].key(pipeline.PREVIEW)


def test_the_outro_keeps_a_voice_under_a_minute_under_a_minute():
    assert outro_frames(30) == round(OUTRO * FPS)
    assert outro_frames(59.6) == round(0.4 * FPS)
    assert outro_frames(60) == 0
    assert outro_frames(61) == round(OUTRO * FPS)  # already over: nothing is cut


def test_motion_follows_the_scene_id_not_its_position():
    style = presets.style_presets()["clean"]  # "varied"
    plan = plan_scene(
        defaults({"id": 3, "narration": "Hi.", "visual_description": "", "mood": ""}),
        b"\x00\x00" * 4800,
        {"words": [{"text": "Hi.", "start": 0.0, "end": 0.1}], "duration": 0.1},
        "k",
        Picture("image", "x.png", {"asset": "a"}),
        style,
        True,
    )
    assert plan.motion() == 2
    still = replace(plan, style=presets.style_presets()["still"])
    assert still.motion() is None
    assert plan.key(FINAL)["motion"] == 2 and "position" not in plan.key(FINAL)


def test_editor_files_vanish_with_the_story(client, headers, ai_studio, database, tmp_path):
    story = voiced(client, headers, ai_studio)
    added = upload(client, headers, story, png(tmp_path)).json()
    assert client.get(added["url"]).status_code == 200
    client.delete(f"/v1/stories/{story['id']}", headers=headers)
    assert rows(database, StoryRecord) == []
    assert client.get(added["url"]).status_code == 404


def test_a_new_story_starts_with_the_configured_engines_voice(client, headers, ai_studio):
    llm, _worker, _images = ai_studio
    from test_story_render import TOPIC
    from test_story_script import sized

    llm.answers.append(sized(70))
    story = client.post("/v1/stories", headers=headers, json={**TOPIC, "targetSeconds": 30}).json()
    assert story["defaults"]["voicePreset"] == "demo-low"  # STORY_TTS_PROVIDER=demo here
    assert {s["voice"] for s in story["scenes"]} == {"missing"}  # chosen, not yet spoken
