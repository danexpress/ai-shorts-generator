"""Clip Factory phase 4: limits, scheduling, manual bundles, submissions, digest, budgets."""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from conftest import assert_error, rows
from social_helpers import drain, targets
from test_factory import CAMPAIGN, FakeBackend, clip_files, factory_source, settings  # noqa: F401
from test_factory_review import get_queue, queue_ready  # noqa: F401

from app.campaigns.db_models import CampaignPostRecord
from app.errors import ApiError
from app.factory.db_models import ScheduleSlotRecord, SubmissionRecord
from app.factory.schedule import free_slot, platform_copy

DAY = 86_400_000


def ms(text):
    return int(datetime.fromisoformat(text).timestamp() * 1000)


# ---------- pure rules ----------


def test_free_slot_respects_cap_spacing_window_and_timezone():
    limit = SimpleNamespace(
        timezone="UTC",
        min_spacing_minutes=180,
        daily_cap=2,
        window_start="08:00",
        window_end="22:00",
    )
    start, until = ms("2026-09-24T06:10:00+00:00"), ms("2026-09-30T00:00:00+00:00")
    taken = []
    for _ in range(3):
        taken.append(free_slot(limit, taken, start, until))
    assert taken == [
        ms("2026-09-24T08:00:00+00:00"),
        ms("2026-09-24T11:00:00+00:00"),
        ms("2026-09-25T08:00:00+00:00"),
    ]
    late = free_slot(limit, [], ms("2026-09-24T22:01:00+00:00"), until)
    assert late == ms("2026-09-25T08:00:00+00:00")  # after the window: next morning
    ny = SimpleNamespace(**{**vars(limit), "timezone": "America/New_York"})
    assert free_slot(ny, [], start, until) == ms("2026-09-24T08:00:00-04:00")
    assert free_slot(limit, [], start, start + 3600_000) is None  # nothing inside the horizon


def test_platform_copy_carries_every_required_element():
    campaign = {
        "required_text": ["Download Acme"], "required_mentions": ["@acme"], "required_links": ["https://acme.example"],
        "required_hashtags": ["#acme"], "disclosure_text": "#ad", "disclosure_placement": "caption",
    }  # fmt: skip
    _metadata, caption = platform_copy("tiktok", "Hire for tomorrow", campaign)
    for needle in [
        "#ad",
        "Hire for tomorrow",
        "Download Acme",
        "@acme",
        "https://acme.example",
        "#acme",
    ]:
        assert needle in caption
    youtube, _ = platform_copy("youtube", "Hire for tomorrow", campaign)
    assert youtube["title"] == "Hire for tomorrow" and youtube["hashtags"] == ["#acme", "#Shorts"]
    with pytest.raises(ApiError, match="280"):
        platform_copy("x", "A" * 200, {**campaign, "required_text": ["B" * 120]})


# ---------- scheduling through the API ----------


LIMITS = {
    "dailyCap": 1,
    "minSpacingMinutes": 180,
    "windowStart": "08:00",
    "windowEnd": "22:00",
    "timezone": "UTC",
}


@pytest.fixture
def approved(client, headers, queue_ready):
    """Both mined moments approved in review (one cut each); a manual TikTok handle mapped."""
    for item in get_queue(client, headers)["items"]:
        client.post(f"/v1/factory/review/{item['moment_id']}", headers=headers,
                    json={"decision": "approve", "variantId": item["variants"][0]["id"]})  # fmt: skip
    campaign = queue_ready.campaign
    client.post(
        f"/v1/campaigns/{campaign['id']}/accounts",
        headers=headers,
        json={"platform": "tiktok", "handle": "@clipsbyme"},
    )
    return campaign


def plan(client, headers, **body):
    response = client.post("/v1/factory/schedule/plan", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_nothing_is_scheduled_without_account_limits(client, headers, approved):
    result = plan(client, headers)
    assert result["scheduled"] == [] and len(result["skipped"]) == 2
    assert all("Set posting limits for @clipsbyme" in s["reason"] for s in result["skipped"])
    accounts = client.get("/v1/factory/accounts", headers=headers).json()
    assert accounts[0]["limits"] is None and accounts[0]["suggested"]["daily_cap"] == 3
    for bad in [
        {**LIMITS, "dailyCap": 0},
        {**LIMITS, "minSpacingMinutes": 5},
        {**LIMITS, "windowEnd": "07:00"},
        {**LIMITS, "timezone": "Mars/Base"},
    ]:
        response = client.put(
            "/v1/factory/accounts/limits",
            headers=headers,
            json={"platform": "tiktok", "handle": "@clipsbyme", **bad},
        )
        assert_error(response, 422, "INVALID_INPUT")


def test_caps_spacing_and_horizon_are_respected(client, headers, approved):
    saved = client.put(
        "/v1/factory/accounts/limits",
        headers=headers,
        json={"platform": "tiktok", "handle": "@ClipsByMe", **LIMITS},
    )
    assert saved.json()[0]["limits"]["daily_cap"] == 1  # handles match case-insensitively
    first = plan(client, headers, horizonDays=1)
    assert len(first["scheduled"]) == 2 and first["skipped"] == []
    days = {datetime.fromtimestamp(s["slot_at"] / 1000, UTC).date() for s in first["scheduled"]}
    assert len(days) == 2  # a cap of one a day puts the second clip on the next day
    assert all(s["method"] == "manual" for s in first["scheduled"])  # a handle: posted by hand
    assert plan(client, headers)["scheduled"] == []  # never scheduled twice
    client.post(f"/v1/factory/slots/{first['scheduled'][1]['id']}/cancel", headers=headers)
    client.put(
        "/v1/factory/accounts/limits",
        headers=headers,
        # Today's one post is used; tomorrow's 13:00 window is past the 1-day horizon.
        json={
            "platform": "tiktok",
            "handle": "@clipsbyme",
            **LIMITS,
            "windowStart": "13:00",
            "windowEnd": "13:30",
        },
    )
    later = plan(client, headers, horizonDays=1)
    assert (
        later["scheduled"] == []
        and "No free slot in the next 1 day" in later["skipped"][0]["reason"]
    )


def test_the_limit_counts_other_campaigns_on_the_same_account(
    client, headers, database, approved, clock
):
    client.put(
        "/v1/factory/accounts/limits",
        headers=headers,
        json={"platform": "tiktok", "handle": "@clipsbyme", **LIMITS, "dailyCap": 3},
    )
    other = client.post("/v1/campaigns", headers=headers, json={**CAMPAIGN, "name": "Other"}).json()
    mapped = client.post(
        f"/v1/campaigns/{other['id']}/accounts",
        headers=headers,
        json={"platform": "tiktok", "handle": "@clipsbyme"},
    ).json()
    busy_at = ms("2026-09-24T14:00:00+00:00")
    with database.transaction() as session:
        session.add(ScheduleSlotRecord(
            id="slot_other", user_id=rows_user(database),
            campaign_id=other["id"], campaign_account_id=mapped["accounts"][0]["id"], account_key="handle:tiktok:@clipsbyme",
            platform="tiktok", variant_id="var_other", render_id="rnd_other", slot_at=busy_at, method="manual",
            caption="x", metadata_json={}, status="scheduled", created_at=1, updated_at=1))  # fmt: skip
    times = sorted(s["slot_at"] for s in plan(client, headers)["scheduled"])
    assert all(abs(t - busy_at) >= 180 * 60_000 for t in times)


def rows_user(database):
    from app.db_models import UserRecord

    return next(u["id"] for u in rows(database, UserRecord) if u["email"] == "maya@example.com")


def test_compliance_is_checked_before_scheduling(client, headers, approved):
    client.put(
        "/v1/factory/accounts/limits",
        headers=headers,
        json={"platform": "tiktok", "handle": "@clipsbyme", **LIMITS},
    )
    strict = {
        **CAMPAIGN,
        "disclosure_text": "#ad",
        "disclosure_placement": "on_screen",
    }  # the renders have no burn-in
    client.put(f"/v1/campaigns/{approved['id']}", headers=headers, json=strict)
    result = plan(client, headers)
    assert result["scheduled"] == [] and "doesn't show" in result["skipped"][0]["reason"]
    client.put(
        f"/v1/campaigns/{approved['id']}",
        headers=headers,
        json={**CAMPAIGN, "allowed_platforms": ["youtube"]},
    )
    assert "Map an account allowed" in plan(client, headers)["skipped"][0]["reason"]
    client.put(
        f"/v1/campaigns/{approved['id']}", headers=headers, json={**CAMPAIGN, "status": "paused"}
    )
    assert "isn't active" in plan(client, headers)["skipped"][0]["reason"]


def test_manual_bundle_live_link_submission_and_digest(client, headers, database, approved):
    client.put(
        "/v1/factory/accounts/limits",
        headers=headers,
        json={"platform": "tiktok", "handle": "@clipsbyme", **LIMITS, "dailyCap": 3},
    )
    (slot, *_rest) = plan(client, headers)["scheduled"]
    bundle = client.get(f"/v1/factory/slots/{slot['id']}/bundle", headers=headers).json()
    assert "download=true" in bundle["downloadUrl"] and bundle["slot"]["caption"]
    assert any("Paste the live post link" in item for item in bundle["checklist"])
    overview = client.get("/v1/factory/schedule", headers=headers).json()
    assert slot["id"] in [s["id"] for s in overview["bundles_due"]]
    assert_error(
        client.post(
            f"/v1/factory/slots/{slot['id']}/live",
            headers=headers,
            json={"liveUrl": "https://evil.example/video/1"},
        ),
        422,
        "INVALID_LIVE_URL",
    )
    live = "https://www.tiktok.com/@clipsbyme/video/7300000000000000009"
    posted = client.post(
        f"/v1/factory/slots/{slot['id']}/live", headers=headers, json={"liveUrl": live}
    )
    assert posted.status_code == 200, posted.text
    assert posted.json()["status"] == "posted" and posted.json()["live_url"] == live
    assert [p["live_url"] for p in rows(database, CampaignPostRecord)] == [
        live
    ]  # through the Clipper gate
    ready = client.get("/v1/factory/schedule", headers=headers).json()["ready_to_submit"]
    assert [r["live_url"] for r in ready] == [live]
    digest = client.get("/v1/factory/digest", headers=headers).json()
    assert live in digest["text"] and "Submit to the campaigns" in digest["text"]
    done = client.patch(
        f"/v1/factory/submissions/{ready[0]['id']}", headers=headers, json={"status": "submitted"}
    )
    assert done.json()["status"] == "submitted" and done.json()["submitted_at"]
    assert client.get("/v1/factory/schedule", headers=headers).json()["ready_to_submit"] == []
    rejected = client.patch(
        f"/v1/factory/submissions/{ready[0]['id']}",
        headers=headers,
        json={"status": "rejected", "rejectionReason": "Too short"},
    )
    assert rejected.json()["rejection_reason"] == "Too short"


def test_canceling_a_slot_lets_the_clip_be_planned_again(client, headers, approved):
    client.put(
        "/v1/factory/accounts/limits",
        headers=headers,
        json={"platform": "tiktok", "handle": "@clipsbyme", **LIMITS, "dailyCap": 3},
    )
    (slot, *_rest) = plan(client, headers)["scheduled"]
    assert (
        client.post(f"/v1/factory/slots/{slot['id']}/cancel", headers=headers).json()["status"]
        == "canceled"
    )
    again = plan(client, headers)["scheduled"]
    assert slot["variant_id"] in [s["variant_id"] for s in again]


def test_budget_alerts_prioritise_and_used_up_budgets_stop(client, headers, approved):
    client.put(
        "/v1/factory/accounts/limits",
        headers=headers,
        json={"platform": "tiktok", "handle": "@clipsbyme", **LIMITS},
    )
    alerts = client.put(
        f"/v1/factory/campaigns/{approved['id']}/budget",
        headers=headers,
        json={"remainingUsd": 40, "alertBelowUsd": 100},
    ).json()
    assert alerts == [
        {
            "campaign_id": approved["id"],
            "campaign_name": "Acme",
            "remaining_usd": 40.0,
            "alert_below_usd": 100.0,
            "used_up": False,
        }
    ]
    assert "running low" in client.get("/v1/factory/digest", headers=headers).json()["text"]
    client.put(
        f"/v1/factory/campaigns/{approved['id']}/budget",
        headers=headers,
        json={"remainingUsd": 0, "alertBelowUsd": 100},
    )
    result = plan(client, headers)
    assert result["scheduled"] == [] and all(
        "budget is used up" in s["reason"] for s in result["skipped"]
    )


def test_api_posting_only_where_the_platform_posts_publicly(
    client, headers, app, database, clock, publishing, approved
):
    worker, _adapters, calls = publishing
    (youtube,) = targets(client, headers, ["youtube"])
    client.post(
        f"/v1/campaigns/{approved['id']}/accounts",
        headers=headers,
        json={"platform": "youtube", "socialAccountId": youtube["social_account_id"]},
    )
    client.put(
        "/v1/factory/accounts/limits",
        headers=headers,
        json={"platform": "youtube", "socialAccountId": youtube["social_account_id"], **LIMITS},
    )
    client.put(
        f"/v1/campaigns/{approved['id']}",
        headers=headers,
        json={**CAMPAIGN, "allowed_platforms": ["youtube"]},
    )
    accounts = app.state.social_accounts
    accounts.settings = replace(accounts.settings, youtube_verified=False)
    first = plan(client, headers, horizonDays=1)["scheduled"][0]
    assert first["method"] == "manual" and "until Google verifies" in first["note"]
    client.post(f"/v1/factory/slots/{first['id']}/cancel", headers=headers)
    accounts.settings = replace(accounts.settings, youtube_verified=True)
    slot = plan(client, headers, horizonDays=1)["scheduled"][0]
    assert slot["method"] == "api" and slot["note"] is None
    (stored,) = [s for s in rows(database, ScheduleSlotRecord) if s["id"] == slot["id"]]
    assert stored["publish_batch_id"]
    clock.advance((slot["slot_at"] - int(clock() * 1000)) / 1000 + 5)
    drain(worker, clock, 30)
    assert app.state.schedule.sync() == 1
    (stored,) = [s for s in rows(database, ScheduleSlotRecord) if s["id"] == slot["id"]]
    assert stored["status"] == "posted" and stored["live_url"] == "https://platform.example/youtube"
    assert calls["youtube"] == 1
    (submission,) = rows(database, SubmissionRecord)
    assert submission["status"] == "ready" and submission["live_url"] == stored["live_url"]
