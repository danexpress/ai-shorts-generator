"""Clip Factory phase 5: metrics, earnings, time, the report and learning from results."""

import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from conftest import rows
from test_factory import (  # noqa: F401
    CAMPAIGN,
    FakeLLM,
    clip_files,
    factory_source,
    settings,
    speech,
)
from test_factory_review import queue_ready  # noqa: F401
from test_factory_schedule import LIMITS, approved, plan  # noqa: F401

from app.factory.db_models import MetricSnapshotRecord, PatternWeightRecord
from app.factory.learning import Learned, hook_type, hour_bucket, learned_for, length_bucket
from app.factory.metrics import MetricsClient, MetricsService, estimated_earnings, post_id_from_url
from app.factory.mining import mine, weighted

HOUR = 3600

# ---------- pure rules ----------


def test_estimated_earnings_follow_min_views_cpm_and_cap():
    campaign = SimpleNamespace(cpm=2.5, min_views=5000, max_payout_per_clip=400)
    assert estimated_earnings(4999, campaign) == 0  # below the minimum: unpaid
    assert estimated_earnings(10_000, campaign) == 25.0
    assert estimated_earnings(1_000_000, campaign) == 400  # capped per clip
    assert (
        estimated_earnings(
            10_000, SimpleNamespace(cpm=None, min_views=None, max_payout_per_clip=None)
        )
        == 0
    )
    assert (
        estimated_earnings(10_000, SimpleNamespace(cpm=1, min_views=None, max_payout_per_clip=None))
        == 10
    )


def test_post_ids_come_from_live_links():
    assert (
        post_id_from_url("youtube", "https://www.youtube.com/shorts/abcDEF12345") == "abcDEF12345"
    )
    assert post_id_from_url("youtube", "https://youtu.be/abcDEF12345") == "abcDEF12345"
    assert (
        post_id_from_url("tiktok", "https://www.tiktok.com/@me/video/7300000000000000001")
        == "7300000000000000001"
    )
    assert post_id_from_url("x", "https://x.com/me/status/123456789") == "123456789"
    assert (
        post_id_from_url("instagram", "https://www.instagram.com/reel/Cx1/") is None
    )  # needs the media id


def test_traits_used_for_learning():
    assert hook_type("Why do founders hire backwards?") == "question"
    assert hook_type("3 hiring mistakes") == "number"
    assert hook_type("Stop hiring for today") == "advice"
    assert hook_type("Your next hire matters most") == "direct"
    assert hook_type("Hiring is a bet on the future") == "statement"
    assert (
        length_bucket(14) == "under 20 s"
        and length_bucket(25) == "20–30 s"
        and length_bucket(61) == "60 s+"
    )
    assert hour_bucket(1758700800000, "UTC") == "06–10"  # 2025-09-24 08:00 UTC
    assert hour_bucket(1758700800000, "America/Los_Angeles") == "22–06"  # 01:00 in LA


# ---------- official API readers (stand-in transport) ----------


def reader(handler, **flags):
    settings = SimpleNamespace(
        metrics_youtube_retention=False,
        metrics_tiktok=False,
        metrics_instagram=False,
        metrics_x=False,
        **flags,
    )
    return MetricsClient(settings, httpx.MockTransport(handler))


def test_metrics_clients_read_each_platforms_own_numbers():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        assert request.headers["Authorization"] == "Bearer tok"
        if "youtube/v3/videos" in str(request.url):
            return httpx.Response(200, json={"items": [{"statistics": {"viewCount": "12345"}}]})
        if "youtubeanalytics" in str(request.url):
            return httpx.Response(200, json={"rows": [[61.5]]})
        if "tiktokapis" in str(request.url):
            assert json.loads(request.content) == {"filters": {"video_ids": ["777"]}}
            return httpx.Response(
                200, json={"data": {"videos": [{"id": "777", "view_count": 900}]}}
            )
        if "graph.instagram.com" in str(request.url):
            return httpx.Response(
                200, json={"data": [{"name": "views", "values": [{"value": 4321}]}]}
            )
        return httpx.Response(200, json={"data": {"public_metrics": {"impression_count": 55}}})

    assert reader(handler).fetch("youtube", "tok", "vid") == (12345, None)
    retained = MetricsClient(
        SimpleNamespace(
            metrics_youtube_retention=True,
            metrics_tiktok=False,
            metrics_instagram=False,
            metrics_x=False,
        ),
        httpx.MockTransport(handler),
    )
    assert retained.fetch("youtube", "tok", "vid") == (12345, 61.5)
    assert reader(handler).fetch("tiktok", "tok", "777") == (900, None)
    assert reader(handler).fetch("instagram", "tok", "m1") == (4321, None)
    assert reader(handler).fetch("x", "tok", "1") == (55, None)
    assert all(url.startswith("https://") for url in seen)


def test_a_missing_permission_is_reported_not_crashed():
    with pytest.raises(PermissionError):
        reader(lambda r: httpx.Response(403, json={})).fetch("youtube", "tok", "vid")


def test_metric_permissions_are_requested_only_when_turned_on():
    from app.social.adapters import METRIC_SCOPES, publishers
    from app.social.config import SocialSettings

    plain = publishers(SocialSettings(), None)
    assert "video.list" not in plain["tiktok"].scopes
    on = publishers(
        replace(SocialSettings(), metrics_tiktok=True, metrics_youtube_retention=True), None
    )
    assert "video.list" in on["tiktok"].scopes
    assert "https://www.googleapis.com/auth/yt-analytics.readonly" in on["youtube"].scopes
    from test_no_engagement import REVIEWED_SCOPES

    assert {
        scope for _flag, scope in METRIC_SCOPES.values()
    } <= REVIEWED_SCOPES  # read-only, reviewed


# ---------- from posts to the report ----------


@pytest.fixture
def posted(client, headers, database, approved):
    """Two clips posted by hand on TikTok and logged; returns their submission ids."""
    client.put(
        "/v1/factory/accounts/limits",
        headers=headers,
        json={"platform": "tiktok", "handle": "@clipsbyme", **LIMITS, "dailyCap": 3},
    )
    client.put(
        f"/v1/campaigns/{approved['id']}",
        headers=headers,
        json={**CAMPAIGN, "cpm": 2.0, "min_views": 1000, "max_payout_per_clip": 50},
    )
    ids = []
    for n, slot in enumerate(plan(client, headers)["scheduled"]):
        url = f"https://www.tiktok.com/@clipsbyme/video/73000000000000000{n:02d}"
        assert (
            client.post(
                f"/v1/factory/slots/{slot['id']}/live", headers=headers, json={"liveUrl": url}
            ).status_code
            == 200
        )
    for sub in client.get("/v1/factory/schedule", headers=headers).json()["ready_to_submit"]:
        ids.append(sub["id"])
    assert len(ids) == 2
    return SimpleNamespace(campaign=approved, submissions=ids)


def test_report_earnings_per_hour_from_views_time_and_payouts(
    client, headers, database, clock, posted
):
    first, second = posted.submissions
    entered = client.post(
        f"/v1/factory/submissions/{first}/views", headers=headers, json={"views": 30_000}
    ).json()
    assert entered["estimated_earnings_usd"] == 50  # 60 capped at 50
    client.post(
        f"/v1/factory/submissions/{second}/views", headers=headers, json={"views": 500}
    )  # under the minimum
    started = client.post(
        "/v1/factory/timer/start", headers=headers, json={"campaignId": posted.campaign["id"]}
    ).json()
    assert started["timer"]["campaign_name"] == "Acme"
    clock.advance(2 * HOUR)
    from conftest import login

    headers = login(client)
    client.post("/v1/factory/timer/stop", headers=headers)
    report = client.get("/v1/factory/report", headers=headers).json()
    (row,) = [r for r in report["campaigns"] if r["campaign_id"] == posted.campaign["id"]]
    assert row["hours"] == 2.0 and row["views"] == 30_500 and row["estimated_usd"] == 50
    assert row["earnings_per_hour"] == 25.0 and row["earnings_basis"] == "estimated"
    assert row["review_approval_rate"] == 1.0
    client.patch(
        f"/v1/factory/submissions/{first}",
        headers=headers,
        json={"status": "approved", "payoutUsd": 80},
    )
    client.patch(
        f"/v1/factory/submissions/{second}",
        headers=headers,
        json={"status": "rejected", "rejectionReason": "Too few views"},
    )
    report = client.get("/v1/factory/report", headers=headers).json()
    (row,) = [r for r in report["campaigns"] if r["campaign_id"] == posted.campaign["id"]]
    assert (
        row["paid_usd"] == 80
        and row["earnings_per_hour"] == 40.0
        and row["earnings_basis"] == "paid"
    )
    assert row["submission_approval_rate"] == 0.5
    styles = {r["value"]: r for r in report["breakdowns"]["caption_style"]}
    assert sum(r["posts"] for r in styles.values()) == 2
    assert {r["value"] for r in report["breakdowns"]["platform"]} == {"tiktok"}
    assert report["breakdowns"]["length"][0]["lift"] is not None


def test_campaigns_below_the_threshold_are_deprioritised(client, headers, database, clock, posted):
    client.post(
        f"/v1/factory/submissions/{posted.submissions[0]}/views",
        headers=headers,
        json={"views": 2_000},
    )  # $4
    client.post(
        "/v1/factory/timer/start", headers=headers, json={"campaignId": posted.campaign["id"]}
    )
    clock.advance(3 * HOUR)
    from conftest import login

    headers = login(client)
    client.post("/v1/factory/timer/stop", headers=headers)
    report = client.put(
        "/v1/factory/preferences", headers=headers, json={"minEarningsPerHour": 10}
    ).json()
    (row,) = [r for r in report["campaigns"] if r["campaign_id"] == posted.campaign["id"]]
    assert (
        row["earnings_per_hour"] == pytest.approx(1.33, abs=0.01) and row["deprioritised"] is True
    )
    report = client.put(
        "/v1/factory/preferences", headers=headers, json={"minEarningsPerHour": None}
    ).json()
    assert not any(r["deprioritised"] for r in report["campaigns"])


def test_views_are_pulled_for_connected_accounts_every_six_hours(
    client, headers, database, clock, social, posted
):
    calls = []
    fake_accounts = SimpleNamespace(
        settings=SimpleNamespace(
            metrics_youtube_retention=False,
            metrics_tiktok=True,
            metrics_instagram=False,
            metrics_x=False,
        ),
        token=lambda account_id, user_id, platform: "tok",
    )
    service = MetricsService(database, fake_accounts, clock)
    service.client.fetch = lambda platform, token, post_id: (
        calls.append((platform, post_id)) or (1234, None)
    )
    assert service.pull() == 0  # posted from a handle (not a connected account): typed in instead
    # The same handle connected: its posts are read from the API.
    from social_helpers import targets

    from app.campaigns.db_models import CampaignAccountRecord

    connected = targets(client, headers, ["tiktok"])[0]["social_account_id"]
    with database.transaction() as session:
        session.query(CampaignAccountRecord).update({"social_account_id": connected})
    assert service.pull() == 2 and len(calls) == 2
    assert service.pull() == 0  # not again for six hours
    clock.advance(6 * HOUR + 1)
    assert service.pull() == 2
    snapshots = rows(database, MetricSnapshotRecord)
    assert len(snapshots) == 4 and {s["source"] for s in snapshots} == {"api"}
    service.client.settings = SimpleNamespace(
        metrics_youtube_retention=False,
        metrics_tiktok=False,
        metrics_instagram=False,
        metrics_x=False,
    )
    clock.advance(6 * HOUR + 1)
    assert service.pull() == 0  # TikTok metrics turned off: nothing is read


# ---------- feeding results back ----------


def add_patterns(database, user_id, items):
    from app.store import oid

    with database.transaction() as session:
        for dimension, value, posts, lift in items:
            session.add(PatternWeightRecord(id=oid("pat"), user_id=user_id, dimension=dimension, value=value, posts=posts,
                                            avg_views=1000 * lift, lift=lift, updated_at=1))  # fmt: skip


def test_learned_guidance_bonus_and_caption_order(database, client, headers):
    from app.db_models import UserRecord

    user = next(u["id"] for u in rows(database, UserRecord) if u["email"] == "maya@example.com")
    add_patterns(database, user, [
        ("hook_type", "question", 6, 2.0), ("length", "20–30 s", 4, 1.5), ("hook_type", "statement", 5, 0.5),
        ("caption_style", "creator-pop", 4, 1.8), ("hook_type", "number", 2, 4.0),  # too few posts to trust
    ])  # fmt: skip
    with database.transaction() as session:
        learned = learned_for(session, user, 1)
    assert any("Hooks phrased as question lines got 2.0×" in g for g in learned.guidance)
    assert any("only got 0.5×" in g for g in learned.guidance)
    assert not any("number" in g for g in learned.guidance)
    assert learned.bonus("Why does this work?", 25) == 0.792  # 0.5 + 0.292, capped at ±1
    assert learned.bonus("A plain statement", 50) == -0.5
    assert learned.preset_order()[0] == "creator-pop"


def test_mining_uses_what_was_learned(settings):
    cheap = FakeLLM({"candidates": [
        {"start": 0, "end": 12, "hook": 7, "clarity": 7, "campaign_fit": 7, "hooks": ["A plain statement"], "reason": "a"},
        {"start": 24, "end": 36, "hook": 7, "clarity": 7, "campaign_fit": 7, "hooks": ["Why does this work?"], "reason": "b"},
    ]})  # fmt: skip
    learned = Learned(
        guidance=["Questions got 2.0× average views."], lifts={("hook_type", "question"): 2.0}
    )
    found = mine(
        speech(40),
        40,
        CAMPAIGN,
        replace(settings, mining_escalate_top=0),
        cheap,
        None,
        learned=learned,
    )
    assert (
        "Questions got 2.0×" in cheap.calls[0]["system"]
        and "the brief still comes first" in cheap.calls[0]["system"]
    )
    assert found[0]["hook"] == "Why does this work?" and found[0]["pattern_bonus"] == 0.5
    assert found[0]["score"] == round(weighted(found[0]["scores"]) + 0.5, 3)
