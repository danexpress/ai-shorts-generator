"""Smart Edit phase 3: B-roll and product visuals."""

import io
import json
from pathlib import Path

import av
import httpx
import pytest
from conftest import assert_error, login, ready, rows
from PIL import Image
from test_smartedit_core import WORDS
from test_smartedit_shots import ScriptedModel, real_source, reference, source, start  # noqa: F401

from app.renderer import ffmpeg_path
from app.smartedit import assets as asset_store
from app.smartedit.broll import Chooser, moments_from, overlay_for, product_card, stat_card
from app.smartedit.compile import PREVIEW, build
from app.smartedit.db_models import EditAssetRecord
from app.smartedit.edl import EDL, Context, EditRules, Meta, Overlay, Segment, Source, validate
from app.smartedit.relevance import acceptable
from app.smartedit.relevance import score as relevance_score
from app.smartedit.service import SmartEditRunner
from app.smartedit.sources import (
    Candidate,
    Pexels,
    Pixabay,
    RateLimit,
    SearchCache,
    SourceUnavailable,
)


def png(color=(220, 30, 30), size=(400, 700)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


def jpeg(color=(30, 30, 220), size=(400, 700)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "JPEG")
    return out.getvalue()


PEXELS_PHOTOS = {
    "photos": [
        {
            "id": 101,
            "url": "https://www.pexels.com/photo/101/",
            "photographer": "Ana Lens",
            "photographer_url": "https://www.pexels.com/@ana",
            "width": 3000,
            "height": 4000,
            "src": {
                "medium": "https://images.pexels.com/101-m.jpg",
                "portrait": "https://images.pexels.com/101-p.jpg",
            },
        },
        {
            "id": 102,
            "url": "https://www.pexels.com/photo/102/",
            "photographer": "Bo Shutter",
            "photographer_url": "https://www.pexels.com/@bo",
            "width": 3000,
            "height": 4000,
            "src": {
                "medium": "https://images.pexels.com/102-m.jpg",
                "portrait": "https://images.pexels.com/102-p.jpg",
            },
        },
    ]
}
PIXABAY_PHOTOS = {
    "hits": [
        {
            "id": 7,
            "pageURL": "https://pixabay.com/photos/coins-7/",
            "user": "cam",
            "user_id": 55,
            "webformatURL": "https://pixabay.com/get/7_640.jpg",
            "largeImageURL": "https://pixabay.com/get/7_1280.jpg",
            "imageWidth": 1280,
            "imageHeight": 1920,
        }
    ]
}


class FakeWeb:
    """Answers stock API requests and file downloads; records every request."""

    def __init__(self, status=200):
        self.requests, self.status = [], status

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "api.pexels.com":
            if self.status != 200:
                return httpx.Response(self.status, headers={"Retry-After": "120"})
            return httpx.Response(200, json=PEXELS_PHOTOS)
        if host == "pixabay.com" and path.startswith("/api"):
            return httpx.Response(200, json=PIXABAY_PHOTOS)
        if path.endswith(".jpg"):
            color = (30, 30, 220) if "101" in path else (20, 160, 20)
            return httpx.Response(200, content=jpeg(color), headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


class Judge:
    """A stand-in vision model: scores each image by a function of its dominant colour."""

    model = "vision"

    def __init__(self, rule):
        self.rule, self.calls = rule, 0

    def complete(self, system, cached, variable, schema, images=None):
        self.calls += 1
        scores = []
        for index, (_kind, data) in enumerate(images or []):
            import base64

            with Image.open(io.BytesIO(base64.b64decode(data))) as image:
                r, g, b = image.convert("RGB").resize((1, 1)).getpixel((0, 0))
            scores.append({"index": index, **self.rule((r, g, b))})
        return {"scores": scores}


def blue_is_good(rgb):
    _r, _g, b = rgb
    return {"score": 9 if b > 150 else 3, "identifiable_people": False, "brands": False}


# ---------- stock adapters ----------


def test_pexels_search_records_credits_and_licence(tmp_path):
    web = FakeWeb()
    pexels = Pexels("key", client=web.client(), cache=SearchCache(tmp_path), limit=RateLimit(5, 60))
    found = pexels.search({"query": "coffee beans", "media": "image"})
    assert [c.source_id for c in found] == ["101", "102"]
    first = found[0]
    assert first.author == "Ana Lens" and first.author_url == "https://www.pexels.com/@ana"
    assert first.attribution == "Photo by Ana Lens on Pexels"
    assert (
        "Pexels License" in first.licence and first.licence_url == "https://www.pexels.com/license/"
    )
    assert web.requests[0].headers["Authorization"] == "key"
    assert web.requests[0].url.params["orientation"] == "portrait"


def test_pixabay_searches_are_cached_for_24_hours_and_safe(tmp_path):
    web = FakeWeb()
    now = [1_000_000.0]
    cache = SearchCache(tmp_path, clock=lambda: now[0])
    pixabay = Pixabay("key", client=web.client(), cache=cache, limit=RateLimit(5, 60))
    found = pixabay.search({"query": "coins", "media": "image"})
    assert found[0].attribution == "by cam via Pixabay"
    assert found[0].author_url == "https://pixabay.com/users/cam-55/"
    assert web.requests[0].url.params["safesearch"] == "true"
    pixabay.search({"query": "coins", "media": "image"})
    assert len(web.requests) == 1  # served from the 24-hour cache


def test_rate_limits_and_429_stop_a_source():
    clock = [0.0]
    limit = RateLimit(2, 60, clock=lambda: clock[0])
    limit.take(), limit.take()
    with pytest.raises(SourceUnavailable):
        limit.take()
    clock[0] = 61
    limit.take()  # the window moved on
    web = FakeWeb(status=429)
    pexels = Pexels("key", client=web.client(), limit=RateLimit(5, 60, clock=lambda: clock[0]))
    with pytest.raises(SourceUnavailable, match="429"):
        pexels.search({"query": "x", "media": "image"})
    with pytest.raises(SourceUnavailable, match="rate limited"):
        pexels.search({"query": "y", "media": "image"})  # blocked for Retry-After
    assert len(web.requests) == 1
    with pytest.raises(SourceUnavailable, match="PEXELS_API_KEY"):
        Pexels("")


# ---------- relevance ----------


def test_relevance_scores_thumbnails_and_rejects_brands_in_sponsored_clips(tmp_path):
    blue, red = tmp_path / "b.jpg", tmp_path / "r.jpg"
    blue.write_bytes(jpeg((30, 30, 220)))
    red.write_bytes(jpeg((220, 30, 30)))
    candidates = [
        Candidate(source="pexels", kind="stock", media="image", thumb_url=str(p))
        for p in (red, blue)
    ]
    results = relevance_score(Judge(blue_is_good), {"text": "the sea"}, candidates, sponsored=True)
    assert [r["score"] for r in results] == [3, 9]
    assert acceptable(results[1], candidates[1], 6, True) == (True, "")
    assert not acceptable(results[0], candidates[0], 6, True)[0]
    branded = {"score": 9, "identifiable_people": False, "brands": True}
    assert "brand" in acceptable(branded, candidates[1], 6, sponsored=True)[1]
    assert acceptable(branded, candidates[1], 6, sponsored=False)[0]
    assert "checked" in acceptable(None, candidates[1], 6, False)[1]  # unscored stock: not used
    campaign = Candidate(source="campaign", kind="campaign", media="image")
    assert acceptable(None, campaign, 6, True)[0]  # the campaign's own assets need no score


# ---------- planning ----------


HEARD = [dict(w, start=w["start"] - 10, end=w["end"] - 10) for w in WORDS]  # output time


def test_plan_answers_become_spaced_timed_moments():
    answer = {
        "moments": [
            {
                "from": "w8",
                "to": "w9",
                "style": "stat",
                "asset_label": None,
                "query": "people",
                "prompt": "",
                "media": "image",
                "label": "9 in 10",
            },
            {
                "from": "w6",
                "to": "w9",
                "style": "product_card",
                "asset_label": "Nope",
                "query": "numbers chart",
                "prompt": "a chart",
                "media": "image",
                "label": "",
            },
            {
                "from": "w0",
                "to": "w1",
                "style": "cutaway",
                "asset_label": None,
                "query": "q",
                "prompt": "",
                "media": "video",
                "label": "",
            },
            {
                "from": "w99",
                "to": "w1",
                "style": "cutaway",
                "asset_label": None,
                "query": "q",
                "prompt": "",
                "media": "video",
                "label": "",
            },
        ]
    }
    moments, problems = moments_from(answer, HEARD, 6.0, 4, {"Acme Mug"})
    assert len(problems) == 1  # the unknown word id
    assert moments[0]["start"] == 1.0  # nothing in the opening second
    # Spaced at least 0.8 s apart: the product card (2.65 s) is too close and is dropped.
    assert [m["style"] for m in moments] == ["cutaway", "stat"]
    stat = moments[1]
    assert stat["label"] == "9 in 10" and stat["start"] == pytest.approx(3.4)


def test_cards_are_transparent_pngs(tmp_path):
    stat_card("73% of buyers", tmp_path / "stat.png")
    product = tmp_path / "mug.png"
    product.write_bytes(png())
    product_card(product, "Acme Mug", tmp_path / "card.png")
    for name in ("stat.png", "card.png"):
        with Image.open(tmp_path / name) as image:
            assert image.mode == "RGBA" and image.getpixel((0, 0))[3] == 0  # rounded corner


# ---------- choosing ----------


def chooser(database, settings, user, *, rules=None, web=None, judge=None, ai=None, campaign=None):
    web, rules = web or FakeWeb(), rules or EditRules()
    stock = [
        Pexels("k", client=web.client(), limit=RateLimit(50, 60)),
        Pixabay("k", client=web.client(), limit=RateLimit(50, 60)),
    ]
    return Chooser(
        database, settings, user_id=user, campaign_id=campaign, rules=rules, sponsored=campaign is not None,
        now=1, ffmpeg=ffmpeg_path(), vision=judge or Judge(blue_is_good), http=web.client(),
        stock=stock if rules.allow_stock else [], ai=ai,
    )  # fmt: skip


def maya(database):
    from app.db_models import UserRecord

    return next(u["id"] for u in rows(database, UserRecord) if u["email"] == "maya@example.com")


class FakeAI:
    source = "flux"

    def __init__(self, color=(30, 30, 200)):
        self.color, self.calls = color, 0

    def generate(self, moment, folder):
        self.calls += 1
        path = Path(folder) / "generated.jpg"
        path.write_bytes(jpeg(self.color))
        return Candidate(source="flux", kind="ai", media="image", thumb_url=str(path),
                         licence="AI-generated with FLUX.1-schnell", attribution="AI-generated image",
                         query=moment["query"], extra={"path": path, "content_type": "image/jpeg"})  # fmt: skip


def moment(**extra):
    return {"id": "m1", "start": 1.0, "end": 3.0, "text": "check the numbers", "style": "cutaway",
            "asset_label": None, "query": "spreadsheet numbers", "prompt": "a spreadsheet", "media": "image",
            "label": ""} | extra  # fmt: skip


def test_stock_is_downloaded_once_with_its_licence(client, database, settings):
    user = maya(database)
    picked = chooser(database, settings, user).choose(moment())
    (asset,) = rows(database, EditAssetRecord)
    assert picked["asset_id"] == asset["id"]
    assert asset["source"] == "pexels" and asset["kind"] == "stock"
    assert asset["attribution"] == "Photo by Ana Lens on Pexels" and asset["page_url"].endswith(
        "/101/"
    )
    assert asset["licence"].startswith("Pexels License") and asset["thumb_name"]
    used = [c for c in picked["candidates"] if c["used"]]
    assert len(used) == 1 and used[0]["score"] == 9
    again = chooser(database, settings, user).choose(moment(id="m2"))
    assert (
        again["asset_id"] == asset["id"] and len(rows(database, EditAssetRecord)) == 1
    )  # same file


def test_sources_fall_back_in_order_and_skip_when_nothing_fits(client, database, settings):
    user = maya(database)
    hates_everything = Judge(
        lambda rgb: {"score": 2, "identifiable_people": False, "brands": False}
    )
    ai = FakeAI()
    picked = chooser(database, settings, user, judge=hates_everything, ai=ai).choose(moment())
    assert picked["asset_id"] is None and "No source" in picked["skipped"]
    assert {c["source"] for c in picked["candidates"]} == {"pexels", "pixabay", "flux"}
    assert ai.calls == 1
    no_stock = chooser(database, settings, user, rules=EditRules(allow_stock=False), ai=FakeAI())
    picked = no_stock.choose(moment())
    (asset,) = rows(database, EditAssetRecord)
    assert asset["source"] == "flux" and asset["kind"] == "ai" and picked["asset_id"] == asset["id"]
    no_ai = chooser(
        database,
        settings,
        user,
        rules=EditRules(allow_stock=False, allow_ai_images=False),
        ai=FakeAI(),
    )
    assert no_ai.choose(moment(id="m3"))["asset_id"] is None


def test_campaign_assets_come_first_and_become_product_cards(client, headers, database, settings):
    campaign = client.post("/v1/campaigns", headers=headers, json={"name": "Acme"}).json()
    uploaded = client.post(
        f"/v1/campaigns/{campaign['id']}/assets?label=Acme Mug",
        headers={**headers, "Content-Type": "image/png"},
        content=png(),
    )
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["licence"] == "Supplied by the Acme campaign for its clips"
    web = FakeWeb()
    likes = Judge(lambda rgb: {"score": 8, "identifiable_people": False, "brands": False})
    pick = chooser(
        database, settings, maya(database), web=web, judge=likes, campaign=campaign["id"]
    )
    assert pick.labels() == ["Acme Mug"]
    result = pick.choose(moment(style="product_card", asset_label="Acme Mug", label="Acme Mug"))
    card = next(a for a in rows(database, EditAssetRecord) if a["id"] == result["asset_id"])
    assert card["source"] == "card" and "campaign asset" in card["licence"]
    assert not web.requests  # no stock search was needed
    stat = pick.choose(moment(style="stat", label="9 in 10"))
    assert (
        next(a for a in rows(database, EditAssetRecord) if a["id"] == stat["asset_id"])["kind"]
        == "graphic"
    )


# ---------- validation and rendering ----------


def edl_with(overlays, duration=30):
    return EDL(
        source=Source(project_id="p", duration=duration, width=1920, height=1080, fps=30),
        segments=[Segment(id="s1", start=1.0, end=5.0)],
        overlays=overlays,
        meta=Meta(),
    )


def test_a_campaigns_assets_stay_in_its_own_clips():
    assets = {"a": {"kind": "campaign", "licence": "Supplied", "campaign_id": "cmp_1"}}
    edl = edl_with([Overlay(id="o1", asset_id="a", start=1, end=2)])
    assert validate(edl, Context(source_duration=30, assets=assets, campaign_id="cmp_1")).ok
    other = validate(edl, Context(source_duration=30, assets=assets, campaign_id="cmp_2"))
    assert "another campaign" in other.errors[0]


def colours(path: Path, times):
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        frames = [f.to_ndarray(format="rgb24") for f in container.decode(video=0)]
    rate = float(stream.average_rate)
    return [
        frames[min(len(frames) - 1, round(t * rate))].reshape(-1, 3).mean(axis=0) for t in times
    ]


def test_overlays_render_on_the_timeline(source, tmp_path):  # noqa: F811
    red = tmp_path / "red.png"
    red.write_bytes(png((230, 20, 20), (1080, 1920)))
    blue = tmp_path / "blue.jpg"
    blue.write_bytes(jpeg((20, 20, 230), (800, 600)))
    overlays = [
        Overlay(
            id="o1",
            asset_id="red",
            style="cutaway",
            start=0.5,
            end=1.5,
            transition="zoom",
            motion="kenburns",
        ),
        Overlay(
            id="o2",
            asset_id="blue",
            style="pip",
            position="top_right",
            start=2.0,
            end=3.5,
            transition="slide",
        ),
    ]
    out = tmp_path / "overlays.mp4"
    command = build(
        edl_with(overlays), str(source), str(out), PREVIEW, ffmpeg_path(),
        assets={"red": (str(red), "image"), "blue": (str(blue), "image")},
    )  # fmt: skip
    import subprocess

    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr[-1000:]
    before, cutaway, after, pip = colours(out, [0.2, 1.0, 1.7, 3.2])
    assert cutaway[0] > 150 and cutaway[2] < 80  # full-screen red while the cutaway shows
    assert before[0] < 120 and after[0] < 120  # the speaker's footage around it
    assert pip[2] > after[2] + 10  # the blue inset adds blue to the frame
    with av.open(str(out)) as container:
        assert container.streams.video[0].frames == 120  # overlays never change the length


# ---------- API and the runner ----------


def test_campaign_asset_library_api(client, headers, database):
    campaign = client.post("/v1/campaigns", headers=headers, json={"name": "Acme"}).json()
    url = f"/v1/campaigns/{campaign['id']}/assets?label=Logo"
    assert_error(
        client.post(url, headers={**headers, "Content-Type": "application/pdf"}, content=b"%PDF"),
        415,
        "INVALID_INPUT",
    )
    assert_error(
        client.post(url, headers={**headers, "Content-Type": "image/png"}, content=b"not a png"),
        422,
        "INVALID_INPUT",
    )
    asset = client.post(url, headers={**headers, "Content-Type": "image/png"}, content=png()).json()
    listed = client.get(
        f"/v1/smart-edit-assets?campaignId={campaign['id']}", headers=headers
    ).json()
    assert [a["id"] for a in listed] == [asset["id"]]
    thumb = client.get(listed[0]["thumbUrl"])
    assert thumb.status_code == 200 and thumb.content[:3] == b"\xff\xd8\xff"
    other = login(client, "jon@example.com")
    assert_error(
        client.post(url, headers={**other, "Content-Type": "image/png"}, content=png()),
        404,
        "NOT_FOUND",
    )
    assert_error(
        client.delete(f"/v1/smart-edit-assets/{asset['id']}", headers=other), 404, "NOT_FOUND"
    )
    assert client.delete(f"/v1/smart-edit-assets/{asset['id']}", headers=headers).status_code == 204
    assert rows(database, EditAssetRecord) == []


def draft_then_broll():
    """models(): the draft (keep everything), then the B-roll plan (one cutaway)."""
    answers = [
        {"hook": None, "keep": [{"from": "w0", "to": "w30"}], "emphasis": [], "notes": "Whole clip."},
        {"moments": [{"from": "w4", "to": "w9", "style": "cutaway", "asset_label": None, "query": "ocean waves",
                      "prompt": "ocean waves", "media": "image", "label": ""}]},
    ]  # fmt: skip
    return lambda: [ScriptedModel(answers.pop(0))] if answers else []


def test_an_ai_draft_adds_licensed_b_roll_and_renders_it(
    client,
    headers,
    clock,
    database,
    settings,
    source,  # noqa: F811 - a fixture
):
    project = ready(client, headers, clock, durationSec=30)
    real_source(database, settings, project, source)
    created = start(client, headers, project, draft="ai")
    web = FakeWeb()
    runner = SmartEditRunner(
        database, settings, clock, models=draft_then_broll(), vision=Judge(blue_is_good),
        broll_sources={"stock": [Pexels("k", client=web.client(), limit=RateLimit(50, 60))], "http": web.client(), "ai": None},
    )  # fmt: skip
    runner.run()
    edit = client.get(f"/v1/smart-edits/{created['id']}", headers=headers).json()
    assert edit["status"] == "ready", edit["error"]
    (overlay,) = edit["edl"]["overlays"]
    assert overlay["style"] == "cutaway" and overlay["motion"] == "kenburns"
    (asset,) = edit["assets"]
    assert asset["attribution"] == "Photo by Ana Lens on Pexels" and asset["thumbUrl"]
    assert edit["moments"][0]["asset_id"] == asset["id"]
    client.post(
        f"/v1/smart-edits/{edit['id']}/render", headers=headers, json={"quality": "preview"}
    )
    runner.run()
    edit = client.get(f"/v1/smart-edits/{edit['id']}", headers=headers).json()
    assert edit["render"]["status"] == "done", edit["render"]["error"]


def test_a_brief_that_bans_b_roll_gets_none(client, headers, clock, database, settings, source):  # noqa: F811
    project = ready(client, headers, clock, durationSec=30)
    real_source(database, settings, project, source)
    campaign = client.post(
        "/v1/campaigns", headers=headers, json={"name": "Plain", "allow_broll": False}
    ).json()
    client.post(
        f"/v1/campaigns/{campaign['id']}/sources", headers=headers, json={"projectId": project}
    )
    created = start(client, headers, project, draft="ai")
    SmartEditRunner(database, settings, clock, models=draft_then_broll(), vision=False).run()
    edit = client.get(f"/v1/smart-edits/{created['id']}", headers=headers).json()
    assert edit["edl"]["overlays"] == [] and any("bans B-roll" in f for f in edit["fixes"])
    assert rows(database, EditAssetRecord) == []


def test_deleting_the_account_removes_asset_files(client, headers, database, settings):
    campaign = client.post("/v1/campaigns", headers=headers, json={"name": "Acme"}).json()
    client.post(
        f"/v1/campaigns/{campaign['id']}/assets?label=Logo",
        headers={**headers, "Content-Type": "image/png"},
        content=png(),
    )
    files = list(asset_store.asset_dir(settings).iterdir())
    assert files
    body = json.dumps({"confirmEmail": "maya@example.com"})
    response = client.request(
        "DELETE", "/v1/me", headers={**headers, "Content-Type": "application/json"}, content=body
    )
    assert response.status_code in (200, 202, 204), response.text
    assert not any(f.exists() for f in files)


def test_overlay_for_picks_position_and_motion():
    still = overlay_for(moment(asset_id="a"), 1, "image")
    assert (still.position, still.transition, still.motion) == ("full", "zoom", "kenburns")
    video = overlay_for(moment(asset_id="a"), 2, "video")
    assert (video.transition, video.motion) == ("cut", "none")
    inset = overlay_for(moment(style="pip", asset_id="a"), 3, "image")
    assert (inset.position, inset.transition) == ("top_right", "slide")
