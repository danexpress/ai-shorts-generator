"""Clip Factory phase 3: the review queue."""

import pytest
from conftest import assert_error, login, rows
from test_factory import CAMPAIGN, FakeBackend, clip_files, factory_source, settings  # noqa: F401

from app.db_models import RenderRecord
from app.factory.db_models import MomentRecord, ReviewDecisionRecord, VariantRecord
from app.factory.render import RenderPool


@pytest.fixture
def queue_ready(database, settings, clock, factory_source):
    """Six rendered variants (two approved moments) that passed QA."""
    RenderPool(database, settings, clock, FakeBackend()).run()
    with database.transaction() as session:
        for variant in session.query(VariantRecord):
            variant.qa_status = "passed"
    return factory_source


def get_queue(client, headers, **query):
    response = client.get("/v1/factory/review", headers=headers, params=query)
    assert response.status_code == 200, response.text
    return response.json()


def test_queue_is_ranked_by_score_with_passed_variants_and_signed_videos(
    client, headers, queue_ready
):
    queue = get_queue(client, headers)
    assert queue["remaining"] == 2 and len(queue["items"]) == 2
    scores = [item["score"] for item in queue["items"]]
    assert scores == sorted(scores, reverse=True)
    first = queue["items"][0]
    assert first["campaign_name"] == "Acme" and len(first["variants"]) == 3
    assert first["variants"][0]["url"].startswith("/v1/rendered/rnd_")
    assert client.get(first["variants"][0]["url"]).status_code == 200
    assert set(queue["reasons"]) >= {"weak_hook", "off_brief", "bad_cut"}
    assert get_queue(client, headers, campaignId="cmp_other")["items"] == []
    assert get_queue(client, headers, campaignId=first["campaign_id"])["remaining"] == 2


def test_variants_that_did_not_pass_qa_are_not_shown(client, headers, database, queue_ready):
    with database.transaction() as session:
        for variant in session.query(VariantRecord).filter_by(number=2):
            variant.qa_status = "discarded"
    first = get_queue(client, headers)["items"][0]
    assert [v["number"] for v in first["variants"]] == [1, 3]


def test_approving_keeps_exactly_one_variant(client, headers, database, queue_ready):
    item = get_queue(client, headers)["items"][0]
    chosen = item["variants"][1]["id"]
    response = client.post(
        f"/v1/factory/review/{item['moment_id']}",
        headers=headers,
        json={"decision": "approve", "variantId": chosen, "msOnClip": 6400},
    )
    assert response.status_code == 200, response.text
    assert response.json()["review_status"] == "accepted"
    statuses = {
        v["id"]: v["review_status"]
        for v in rows(database, VariantRecord)
        if v["moment_id"] == item["moment_id"]
    }
    assert list(statuses.values()).count("approved") == 1 and statuses[chosen] == "approved"
    assert list(statuses.values()).count("not_chosen") == 2
    queue = get_queue(client, headers)
    assert queue["remaining"] == 1 and item["moment_id"] not in [
        i["moment_id"] for i in queue["items"]
    ]
    assert queue["stats"] == {
        "decided_today": 1,
        "approved_today": 1,
        "rejected_today": 0,
        "median_seconds_per_clip": 6.4,
    }


def test_rejecting_needs_a_reason_and_drops_the_moment(client, headers, database, queue_ready):
    item = get_queue(client, headers)["items"][0]
    url = f"/v1/factory/review/{item['moment_id']}"
    assert_error(
        client.post(url, headers=headers, json={"decision": "reject"}), 422, "INVALID_INPUT"
    )
    assert_error(
        client.post(url, headers=headers, json={"decision": "reject", "reason": "meh"}),
        422,
        "INVALID_INPUT",
    )
    response = client.post(
        url, headers=headers, json={"decision": "reject", "reason": "weak_hook", "msOnClip": 3000}
    )
    assert response.json()["review_status"] == "rejected"
    assert {
        v["review_status"]
        for v in rows(database, VariantRecord)
        if v["moment_id"] == item["moment_id"]
    } == {"rejected"}
    (decision,) = rows(database, ReviewDecisionRecord)
    assert decision["reason"] == "weak_hook" and decision["ms_on_clip"] == 3000


def test_deciding_again_replaces_the_earlier_decision(client, headers, database, queue_ready):
    item = get_queue(client, headers)["items"][0]
    url = f"/v1/factory/review/{item['moment_id']}"
    client.post(
        url, headers=headers, json={"decision": "approve", "variantId": item["variants"][0]["id"]}
    )
    client.post(url, headers=headers, json={"decision": "reject", "reason": "off_brief"})
    moment = next(m for m in rows(database, MomentRecord) if m["id"] == item["moment_id"])
    assert moment["review_status"] == "rejected"
    assert "approved" not in {
        v["review_status"]
        for v in rows(database, VariantRecord)
        if v["moment_id"] == item["moment_id"]
    }
    assert [d["decision"] for d in rows(database, ReviewDecisionRecord)] == ["approve", "reject"]


def test_only_a_passed_variant_of_the_same_moment_can_be_approved(
    client, headers, database, queue_ready
):
    first, second = get_queue(client, headers)["items"]
    url = f"/v1/factory/review/{first['moment_id']}"
    wrong = client.post(
        url, headers=headers, json={"decision": "approve", "variantId": second["variants"][0]["id"]}
    )
    assert_error(wrong, 409, "INVALID_STATE")
    other = login(client, "jon@example.com")
    assert_error(
        client.post(url, headers=other, json={"decision": "reject", "reason": "other"}),
        404,
        "NOT_FOUND",
    )
    assert get_queue(client, other)["items"] == []


def test_editing_re_renders_the_variant_and_reopens_the_moment(
    client, headers, database, queue_ready
):
    item = get_queue(client, headers)["items"][0]
    variant = item["variants"][0]
    client.post(
        f"/v1/factory/review/{item['moment_id']}",
        headers=headers,
        json={"decision": "approve", "variantId": variant["id"]},
    )
    old_render = next(v for v in rows(database, VariantRecord) if v["id"] == variant["id"])[
        "render_id"
    ]
    response = client.post(f"/v1/factory/variants/{variant['id']}/edit", headers=headers,
                           json={"hookText": "A sharper hook", "captionPreset": "creator-pop"})  # fmt: skip
    assert response.json() == {"variant_id": variant["id"], "status": "queued"}
    edited = next(v for v in rows(database, VariantRecord) if v["id"] == variant["id"])
    assert edited["hook_text"] == "A sharper hook" and edited["caption_preset"] == "creator-pop"
    assert edited["render_id"] is None and edited["qa_status"] is None
    assert old_render not in {r["id"] for r in rows(database, RenderRecord)}
    reopened = get_queue(client, headers)["items"]
    back = next(i for i in reopened if i["moment_id"] == item["moment_id"])
    assert back["review_status"] is None and variant["id"] not in [
        v["id"] for v in back["variants"]
    ]
    assert_error(
        client.post(f"/v1/factory/variants/{variant['id']}/edit", headers=headers, json={"captionPreset": "nope"}),
        422, "INVALID_INPUT",
    )  # fmt: skip
