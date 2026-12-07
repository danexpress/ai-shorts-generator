from datetime import datetime

from conftest import assert_error, login, record
from social_helpers import drain, targets
from test_social_copy import COPY, FakeModel

from app.db_models import RenderRecord
from app.social.autopost import next_slots
from app.social.copy import SocialCopyGenerator

HOUR = 3600
SETTINGS = {"timezone": "UTC", "slots": ["18:00", "13:00"], "platforms": ["youtube", "x"]}


def ms(text):
    return int(datetime.fromisoformat(text).timestamp() * 1000)


def more_renders(client, headers, database, render, count):
    project = record(database, RenderRecord, render)["projectId"]
    clips = client.get(f"/v1/projects/{project}/clips", headers=headers).json()["clips"]
    ids = [render]
    for clip in clips[1 : count + 1]:
        result = client.post(
            f"/v1/projects/{project}/render", headers=headers, json={"clipId": clip["id"]}
        )
        assert result.status_code == 200, result.text
        ids.append(result.json()["id"])
    assert len(ids) == count + 1
    return ids


def setup(client, headers, app, settings=SETTINGS, platforms=("youtube", "x")):
    targets(client, headers, list(platforms))  # connects the accounts
    model = FakeModel()
    app.state.social_copy.generator = SocialCopyGenerator(model)
    response = client.put("/v1/autopost/settings", headers=headers, json=settings)
    assert response.status_code == 200, response.text
    return model


def plan(app):
    while app.state.social_autopost.run_once():
        pass


def queue(client, headers, render_ids):
    return client.post(
        "/v1/autopost/items", headers=headers, json={"render_ids": render_ids, "approved": True}
    )


def test_selected_shorts_take_daily_slots_get_copy_and_publish(
    client, headers, app, database, render, publishing, clock
):
    worker, _adapters, calls = publishing
    model = setup(client, headers, app)
    renders = more_renders(client, headers, database, render, 2)
    view = client.get("/v1/autopost", headers=headers).json()
    assert view["settings"]["slots"] == ["13:00", "18:00"]
    assert {c["render_id"] for c in view["candidates"]} == set(renders)

    response = queue(client, headers, renders)
    assert response.status_code == 200, response.text
    view = response.json()
    # The clock reads 2026-09-24 12:00 UTC: the next three free slots, in selection order.
    assert [(i["render_id"], i["slot_at"]) for i in view["items"]] == [
        (renders[0], ms("2026-09-24T13:00:00+00:00")),
        (renders[1], ms("2026-09-24T18:00:00+00:00")),
        (renders[2], ms("2026-09-25T13:00:00+00:00")),
    ]
    assert view["candidates"] == []
    assert all(i["status"] == "queued" and not i["copy_ready"] for i in view["items"])
    # Renders are kept until a day after their slot, past the normal 7-day expiry.
    assert record(database, RenderRecord, renders[2])["expiresAt"] >= ms(
        "2026-09-26T13:00:00+00:00"
    )

    plan(app)  # copy is written straight away; nothing is scheduled an hour early
    view = client.get("/v1/autopost", headers=headers).json()
    assert all(i["copy_ready"] and i["status"] == "queued" for i in view["items"])
    assert len(model.calls) == 6  # one call per platform per Short
    copy = client.get(f"/v1/renders/{renders[0]}/social-copy", headers=headers).json()["copy"]
    assert copy == {"youtube": COPY["youtube"], "x": COPY["x"]}

    clock.advance(46 * 60)  # 12:46, within 15 minutes of the first slot
    plan(app)
    first = client.get("/v1/autopost", headers=headers).json()["items"][0]
    assert first["status"] == "scheduled"
    assert first["batch"]["scheduled_at"] == first["slot_at"]
    assert {(j["platform"], j["status"]) for j in first["batch"]["jobs"]} == {
        ("youtube", "scheduled"),
        ("x", "scheduled"),
    }
    assert client.get("/v1/autopost", headers=headers).json()["items"][1]["status"] == "queued"

    clock.advance(15 * 60)
    headers = login(client)
    drain(worker, clock)
    first = client.get("/v1/autopost", headers=headers).json()["items"][0]
    assert {(j["status"], bool(j["platform_post_url"])) for j in first["batch"]["jobs"]} == {
        ("published", True)
    }
    assert calls == {"youtube": 1, "x": 1}


def test_queueing_needs_settings_approval_and_connected_accounts(
    client, headers, app, render, publishing
):
    assert_error(queue(client, headers, [render]), 409, "AUTOPOST_NOT_CONFIGURED")
    bad = [
        {**SETTINGS, "slots": ["25:00"]},
        {**SETTINGS, "slots": ["09:00", "09:00"]},
        {**SETTINGS, "timezone": "Mars/Base"},
        {**SETTINGS, "platforms": ["tiktok"]},  # no privacy choice or consent
        {**SETTINGS, "platforms": ["tiktok"], "tiktok": {"privacy": "SELF_ONLY"}},
    ]
    for body in bad:
        assert_error(
            client.put("/v1/autopost/settings", headers=headers, json=body), 422, "INVALID_INPUT"
        )
    tiktok = {
        **SETTINGS,
        "platforms": ["youtube", "tiktok"],
        "tiktok": {"privacy": "SELF_ONLY", "consent": True},
    }
    setup(client, headers, app, tiktok, platforms=("youtube", "x"))
    assert_error(queue(client, headers, [render]), 409, "AUTOPOST_ACCOUNT_MISSING")
    assert client.put("/v1/autopost/settings", headers=headers, json=SETTINGS).status_code == 200
    unapproved = client.post(
        "/v1/autopost/items", headers=headers, json={"render_ids": [render], "approved": False}
    )
    assert_error(unapproved, 422, "INVALID_INPUT")
    assert_error(queue(client, headers, ["rnd_missing"]), 404, "NOT_FOUND")
    assert queue(client, headers, [render]).status_code == 200
    assert_error(queue(client, headers, [render]), 409, "ALREADY_QUEUED")
    other = login(client, "jon@example.com")
    assert_error(
        client.delete(
            f"/v1/autopost/items/{client.get('/v1/autopost', headers=headers).json()['items'][0]['id']}",
            headers=other,
        ),
        404,
        "NOT_FOUND",
    )


def test_saved_copy_is_kept_and_removing_cancels_the_scheduled_posts(
    client, headers, app, render, publishing, clock
):
    model = setup(client, headers, app)
    mine = {"youtube": {**COPY["youtube"], "title": "My own title"}, "x": {"text": "My own post"}}
    saved = client.patch(f"/v1/renders/{render}/social-copy", headers=headers, json={"copy": mine})
    assert saved.status_code == 200, saved.text
    item = queue(client, headers, [render]).json()["items"][0]
    clock.advance(50 * 60)
    plan(app)
    assert model.calls == []  # nothing missing, so nothing generated
    view = client.get("/v1/autopost", headers=headers).json()
    assert view["items"][0]["status"] == "scheduled"
    batch_id = view["items"][0]["batch"]["id"]

    removed = client.delete(f"/v1/autopost/items/{item['id']}", headers=headers)
    assert removed.status_code == 200, removed.text
    assert removed.json()["items"] == []
    assert [c["render_id"] for c in removed.json()["candidates"]] == [render]
    assert client.get(f"/v1/publish-batches/{batch_id}", headers=headers).json()["jobs"] == []


def test_copy_failures_retry_then_fail_and_retry_takes_the_next_slot(
    client, headers, app, render, publishing, clock
):
    model = setup(client, headers, app)
    model.bad = True  # the model keeps returning invalid copy (a 502)
    item = queue(client, headers, [render]).json()["items"][0]
    for _ in range(6):
        plan(app)
        clock.advance(31 * 60)
    headers = login(client)
    failed = client.get("/v1/autopost", headers=headers).json()["items"][0]
    assert failed["status"] == "failed"
    assert failed["error_code"] == "COPY_GENERATION_FAILED"
    assert len(model.calls) == 4

    model.bad = False
    retried = client.post(f"/v1/autopost/items/{item['id']}/retry", headers=headers)
    assert retried.status_code == 200, retried.text
    again = retried.json()["items"][0]
    assert again["status"] == "queued" and again["error_code"] is None
    assert again["slot_at"] == ms("2026-09-24T18:00:00+00:00")  # 13:00 passed at 15:06
    plan(app)
    assert client.get("/v1/autopost", headers=headers).json()["items"][0]["copy_ready"]
    assert_error(
        client.post(f"/v1/autopost/items/{item['id']}/retry", headers=headers), 409, "INVALID_STATE"
    )


def test_overdue_slot_posts_now_and_deleting_the_project_clears_the_queue(
    client, headers, app, render, publishing, clock, database
):
    worker, _adapters, calls = publishing
    setup(client, headers, app)
    queue(client, headers, [render])
    clock.advance(3 * HOUR)  # the worker was down through the 13:00 slot
    headers = login(client)
    plan(app)  # copy
    plan(app)  # hand-off: posts now instead of failing as "in the past"
    item = client.get("/v1/autopost", headers=headers).json()["items"][0]
    assert item["status"] == "scheduled" and item["batch"]["scheduled_at"] is None
    drain(worker, clock)
    assert calls == {"youtube": 1, "x": 1}

    project = record(database, RenderRecord, render)["projectId"]
    assert client.delete(f"/v1/projects/{project}", headers=headers).status_code in (200, 204)
    assert client.get("/v1/autopost", headers=headers).json()["items"] == []


def test_next_slots_use_local_time_and_skip_taken_times():
    now = ms("2026-11-01T08:50:00+00:00")  # 01:50 in Los Angeles, the DST change day
    taken = {ms("2026-11-01T09:00:00-08:00")}
    slots = next_slots(["09:00", "02:00"], "America/Los_Angeles", now, taken, 3)
    assert slots == [
        # Clocks fell back at 02:00 PDT, so 02:00 PST is still 70 minutes away.
        ms("2026-11-01T02:00:00-08:00"),
        ms("2026-11-02T02:00:00-08:00"),  # 09:00 today is taken
        ms("2026-11-02T09:00:00-08:00"),
    ]


def test_queue_links_each_short_to_its_video(client, headers, app, render, publishing):
    setup(client, headers, app)
    candidate = client.get("/v1/autopost", headers=headers).json()["candidates"][0]
    assert candidate["url"].startswith(f"/v1/rendered/{render}?expires=")
    assert client.get(candidate["url"]).status_code == 200
    item = queue(client, headers, [render]).json()["items"][0]
    assert item["url"].startswith(f"/v1/rendered/{render}?expires=")
