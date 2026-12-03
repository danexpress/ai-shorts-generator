"""Clipper Mode phase 2: fingerprints, accounts, the posting gate and manual posts."""

import subprocess
from types import SimpleNamespace

import pytest
from conftest import assert_error, ready, rows
from social_helpers import callback, connect, start, targets
from sqlalchemy import text

from app.campaigns.db_models import CampaignPostRecord, ClipFingerprintRecord
from app.campaigns.fingerprint import frame_hashes, frames_match, near_duplicate, ranges_overlap
from app.renderer import ffmpeg_path
from app.social.db_models import PublishJob

# ---------- fingerprints on real video ----------


@pytest.fixture(scope="module")
def videos(tmp_path_factory):
    folder = tmp_path_factory.mktemp("fingerprints")
    ffmpeg = ffmpeg_path()

    def make(name, source, *filters, start=0):
        path = folder / f"{name}.mp4"
        command = [ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", source]
        if start:
            command += ["-ss", str(start)]
        command += ["-t", "12"]
        if filters:
            command += ["-vf", ",".join(filters)]
        command += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)]
        subprocess.run(command, check=True, capture_output=True, timeout=120)
        return frame_hashes(path, ffmpeg)

    clip = "testsrc2=size=320x568:rate=10:duration=16"
    return {
        "original": make("original", clip),
        "reencoded": make("reencoded", clip, "eq=brightness=0.04", "scale=270:480"),
        "offset": make("offset", clip, start=1),
        "unrelated": make("unrelated", "mandelbrot=size=320x568:rate=10"),
    }


def test_frame_hashes_are_one_per_second(videos):
    assert len(videos["original"]) == 12
    assert all(len(h) == 16 for h in videos["original"])


def test_near_identical_video_matches_and_unrelated_video_does_not(videos):
    assert frames_match(videos["original"], videos["original"])
    assert frames_match(videos["original"], videos["reencoded"])  # resized, brighter, re-encoded
    assert frames_match(videos["original"], videos["offset"])  # starts a second later
    assert not frames_match(videos["original"], videos["unrelated"])
    assert not frames_match(videos["original"][:2], videos["original"][:2])  # too short to judge


def fp(project="prj_a", start=10.0, end=40.0, hashes=()):
    return SimpleNamespace(
        project_id=project, source_start=start, source_end=end, hashes=list(hashes)
    )


def test_source_ranges_overlap_rule():
    assert ranges_overlap(fp(), fp(start=12, end=40))  # a re-cut of the same moment
    assert not ranges_overlap(fp(), fp(start=30, end=60))  # only a third overlaps
    assert not ranges_overlap(fp(), fp(project="prj_b"))  # another video
    assert near_duplicate(fp(), fp(start=11, end=39))


# ---------- accounts: several per platform ----------


def connect_as(client, headers, social, platform, identity_id, name):
    from app.social.adapters.base import Identity

    social[1].identity = lambda token: Identity(identity_id, name, "@" + name, None)
    state, binding = connect(client, headers, platform)
    assert callback(client, state, binding, platform).status_code == 200


def test_several_accounts_per_platform_can_be_connected_labelled_and_removed(
    client, headers, social
):
    connect_as(client, headers, social, "tiktok", "tt-1", "mainclips")
    connect_as(client, headers, social, "tiktok", "tt-2", "backupclips")
    connect_as(client, headers, social, "tiktok", "tt-1", "mainclips")  # a reconnect, not a third
    accounts = client.get("/v1/social-accounts", headers=headers).json()["accounts"]
    assert sorted(a["username"] for a in accounts) == ["@backupclips", "@mainclips"]
    second = next(a for a in accounts if a["username"] == "@backupclips")
    labelled = client.patch(
        f"/v1/social-accounts/tiktok/{second['id']}", headers=headers, json={"label": "Backup"}
    )
    assert labelled.json()["label"] == "Backup"
    gone = client.delete(f"/v1/social-accounts/tiktok?accountId={second['id']}", headers=headers)
    assert gone.status_code == 200
    left = client.get("/v1/social-accounts", headers=headers).json()["accounts"]
    assert [a["username"] for a in left] == ["@mainclips"]


def test_old_databases_drop_the_one_account_per_platform_rule(tmp_path):
    from app.database import Database

    database = Database(f"sqlite+pysqlite:///{tmp_path / 'old.db'}")
    database.initialize()
    with database.engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO users (id,email,display_name,role,invited,active,limit_minutes,"
            "unlimited_usage,password_hash) VALUES ('u','u@example.com','U','creator',1,1,60,0,'x')"
        )
        connection.exec_driver_sql("DROP TABLE social_accounts")
        connection.exec_driver_sql(
            "CREATE TABLE social_accounts (id VARCHAR(40) PRIMARY KEY, user_id VARCHAR(40), "
            "platform VARCHAR(16), platform_user_id VARCHAR(128), account_name VARCHAR(255), "
            "username VARCHAR(255), avatar_url TEXT, access_token_encrypted TEXT, "
            "refresh_token_encrypted TEXT, token_expires_at BIGINT, scopes JSON, status VARCHAR(30), "
            "version INTEGER, created_at BIGINT, updated_at BIGINT, "
            "CONSTRAINT uq_social_user_platform UNIQUE (user_id, platform))"
        )
        connection.exec_driver_sql(
            "INSERT INTO social_accounts VALUES ('soc_1','u','tiktok','p1','A',NULL,NULL,'t',NULL,"
            "1,'[]','connected',1,1,1)"
        )
    database.initialize()
    with database.engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO social_accounts (id,user_id,platform,platform_user_id,account_name,"
                "access_token_encrypted,token_expires_at,scopes,status,version,created_at,updated_at)"
                " VALUES ('soc_2','u','tiktok','p2','B','t',1,'[]','connected',1,1,1)"
            )
        )
        found = connection.exec_driver_sql(
            "SELECT id, label FROM social_accounts ORDER BY id"
        ).all()
    assert found == [("soc_1", None), ("soc_2", None)]
    database.dispose()


# ---------- the posting gate ----------

CAMPAIGN = {
    "name": "Hiring clips",
    "allowed_platforms": ["youtube", "x"],
    "required_hashtags": ["#Hiring"],
    "status": "active",
    "repost_limit": 1,
}


@pytest.fixture
def campaign_render(client, headers, clock, monkeypatch):
    """A campaign, a render of its footage, and fixed frame hashes for every render."""
    from app.routers import renders

    monkeypatch.setattr(renders, "render_short", lambda s, d, *a, **k: d.write_bytes(b"video"))
    hashes = [f"{i:016x}" for i in range(0, 12 * 0x1111, 0x1111)][:12]
    monkeypatch.setattr("app.rendering.frame_hashes", lambda path, ffmpeg: list(hashes))

    def make(body=CAMPAIGN):
        campaign = client.post("/v1/campaigns", headers=headers, json=body).json()
        project = ready(client, headers, clock)
        client.post(
            f"/v1/campaigns/{campaign['id']}/sources", headers=headers, json={"projectId": project}
        )
        clip = client.get(f"/v1/projects/{project}/clips", headers=headers).json()["clips"][0]
        render = client.post(
            f"/v1/projects/{project}/render", headers=headers, json={"clipId": clip["id"]}
        )
        assert render.status_code == 200, render.text
        return campaign, project, clip, render.json()["id"]

    return make


def map_account(client, headers, campaign, **body):
    response = client.post(f"/v1/campaigns/{campaign['id']}/accounts", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()["accounts"][-1]


def test_every_render_gets_a_fingerprint(client, headers, campaign_render, database):
    _campaign, project, clip, render = campaign_render()
    (record,) = [r for r in rows(database, ClipFingerprintRecord) if r["render_id"] == render]
    assert record["project_id"] == project and len(record["hashes"]) == 12
    assert (record["source_start"], record["source_end"]) == (clip["start"], clip["end"])


def test_api_publishing_is_blocked_until_the_brief_is_met(
    client, headers, publishing, campaign_render, database
):
    campaign, _project, _clip, render = campaign_render()
    selected = targets(client, headers, ["youtube"])
    blocked = start(client, headers, render, selected, key="k1")
    assert_error(blocked, 422, "COMPLIANCE_FAILED")
    assert "isn't mapped to the campaign" in blocked.json()["error"]["message"]

    map_account(
        client,
        headers,
        campaign,
        platform="youtube",
        socialAccountId=selected[0]["social_account_id"],
    )
    missing_tag = [{**selected[0], "youtube": {**selected[0]["youtube"], "hashtags": ["#Shorts"]}}]
    blocked = start(client, headers, render, missing_tag, key="k2")
    assert_error(blocked, 422, "COMPLIANCE_FAILED")
    assert '"#Hiring"' in blocked.json()["error"]["message"]
    assert rows(database, PublishJob) == []  # nothing was queued

    published = start(client, headers, render, selected, key="k3")
    assert published.status_code == 202, published.text
    (post,) = rows(database, CampaignPostRecord)
    assert post["method"] == "api" and post["platform"] == "youtube"
    assert post["publish_job_id"] == published.json()["jobs"][0]["id"]


def test_repost_limit_counts_re_renders_of_the_same_clip(
    client, headers, publishing, campaign_render, monkeypatch
):
    campaign, project, clip, render = campaign_render()
    selected = targets(client, headers, ["youtube"])
    map_account(
        client,
        headers,
        campaign,
        platform="youtube",
        socialAccountId=selected[0]["social_account_id"],
    )
    assert start(client, headers, render, selected, key="a").status_code == 202
    again = client.post(
        f"/v1/projects/{project}/render",
        headers=headers,
        json={"clipId": clip["id"], "resolution": 720},
    )
    blocked = start(client, headers, again.json()["id"], selected, key="b")
    assert_error(blocked, 422, "COMPLIANCE_FAILED")
    assert "already posted 1 time(s)" in blocked.json()["error"]["message"]
    client.put(
        f"/v1/campaigns/{campaign['id']}", headers=headers, json={**CAMPAIGN, "repost_limit": 2}
    )
    assert start(client, headers, again.json()["id"], selected, key="c").status_code == 202


def test_failed_api_posts_do_not_count(client, headers, publishing, campaign_render, database):
    campaign, project, clip, render = campaign_render()
    selected = targets(client, headers, ["youtube"])
    map_account(
        client,
        headers,
        campaign,
        platform="youtube",
        socialAccountId=selected[0]["social_account_id"],
    )
    assert start(client, headers, render, selected, key="a").status_code == 202
    with database.transaction() as session:
        for job in session.query(PublishJob):
            job.status = "failed"
    again = client.post(
        f"/v1/projects/{project}/render",
        headers=headers,
        json={"clipId": clip["id"], "resolution": 720},
    )
    assert start(client, headers, again.json()["id"], selected, key="b").status_code == 202


def test_a_clip_can_only_earn_in_one_campaign(client, headers, campaign_render):
    first, _p1, _c1, render_a = campaign_render()
    # The same footage uploaded again for a second campaign: identical frame hashes.
    second, _p2, _c2, render_b = campaign_render({**CAMPAIGN, "name": "Other campaign"})
    a = map_account(client, headers, first, platform="x", handle="@me")
    b = map_account(client, headers, second, platform="x", handle="@me")
    posted = client.post(
        f"/v1/campaigns/{first['id']}/posts",
        headers=headers,
        json={
            "renderId": render_a,
            "campaignAccountId": a["id"],
            "caption": "Hire well #Hiring",
            "liveUrl": "https://x.com/me/status/1234567890",
        },
    )
    assert posted.status_code == 200, posted.text
    blocked = client.post(
        f"/v1/campaigns/{second['id']}/posts",
        headers=headers,
        json={
            "renderId": render_b,
            "campaignAccountId": b["id"],
            "caption": "Hire well #Hiring",
            "liveUrl": "https://x.com/me/status/1234567891",
        },
    )
    assert_error(blocked, 422, "COMPLIANCE_FAILED")
    assert 'already posted for "Hiring clips"' in blocked.json()["error"]["message"]


def test_manual_posting_exports_a_compliant_caption_and_logs_the_live_url(
    client, headers, campaign_render
):
    body = {
        **CAMPAIGN,
        "allowed_platforms": ["tiktok"],
        "required_mentions": ["@acme"],
        "disclosure_text": "#ad",
        "disclosure_placement": "caption",
    }
    campaign, _project, _clip, render = campaign_render(body)
    account = map_account(client, headers, campaign, platform="tiktok", handle="@clipsbyme")
    exported = client.post(
        f"/v1/campaigns/{campaign['id']}/manual-export",
        headers=headers,
        json={"renderId": render, "campaignAccountId": account["id"]},
    ).json()
    assert (
        exported["caption"].startswith("#ad")
        and "@acme" in exported["caption"]
        and "#Hiring" in exported["caption"]
    )
    assert exported["check"]["ok"] is True and "download=true" in exported["downloadUrl"]

    url = f"/v1/campaigns/{campaign['id']}/posts"
    post = {"renderId": render, "campaignAccountId": account["id"], "caption": exported["caption"]}
    assert_error(
        client.post(
            url, headers=headers, json={**post, "liveUrl": "https://evil.example/@me/video/1"}
        ),
        422,
        "INVALID_LIVE_URL",
    )
    assert_error(
        client.post(
            url,
            headers=headers,
            json={
                **post,
                "caption": "no tags",
                "liveUrl": "https://www.tiktok.com/@clipsbyme/video/7300000000000000001",
            },
        ),
        422,
        "COMPLIANCE_FAILED",
    )
    live = "https://www.tiktok.com/@clipsbyme/video/7300000000000000001"
    logged = client.post(url, headers=headers, json={**post, "liveUrl": live})
    assert logged.status_code == 200, logged.text
    assert logged.json()["status"] == "posted" and logged.json()["handle"] == "@clipsbyme"
    assert_error(
        client.post(url, headers=headers, json={**post, "liveUrl": live}), 409, "ALREADY_LOGGED"
    )
    second = client.post(url, headers=headers, json={**post, "liveUrl": live.replace("001", "002")})
    assert_error(second, 422, "COMPLIANCE_FAILED")  # the repost limit is 1
    assert [p["live_url"] for p in client.get(url, headers=headers).json()] == [live]


def test_auto_posting_runs_the_same_gate(client, headers, app, publishing, campaign_render, clock):
    from test_social_autopost import setup

    _campaign, _project, _clip, render = campaign_render()
    setup(client, headers, app, platforms=("youtube", "x"))
    queued = client.post(
        "/v1/autopost/items", headers=headers, json={"render_ids": [render], "approved": True}
    )
    assert queued.status_code == 200, queued.text
    clock.advance(50 * 60)
    while app.state.social_autopost.run_once():
        pass
    item = client.get("/v1/autopost", headers=headers).json()["items"][0]
    assert item["status"] == "failed" and item["error_code"] == "COMPLIANCE_FAILED"
    assert "isn't mapped" in item["error_message_safe"]
