"""Monthly AI allowance, per-minute limits and token accounting."""

import dataclasses

from conftest import assert_error, login, ready, rows
from test_highlights import FakeLLM
from test_story_script import sized
from test_transcription import FakeTranscriber, start, worker

from app.db_models import AiUsageRecord, UserRecord
from app.llm import LLMUnavailable, Usage

NEXT_MONTH = 7 * 86_400  # the test clock starts on 24 September


def limit(database, email, actions, unlimited=False):
    with database.transaction() as session:
        user = session.query(UserRecord).filter_by(email=email).one()
        user.aiLimitMonthly, user.unlimitedUsage = actions, unlimited


def regenerate(client, headers, project):
    return client.post(
        f"/v1/projects/{project}/analysis-runs", headers=headers, json={"goal": "viral"}
    )


def test_regenerating_moments_counts_against_the_monthly_allowance(client, database, clock):
    headers = login(client, "jon@example.com")
    limit(database, "jon@example.com", 2)
    project = ready(client, headers, clock)
    for _ in range(2):
        assert regenerate(client, headers, project).status_code == 200
        clock.advance(61)  # finish the run and leave the per-minute window
    assert_error(regenerate(client, headers, project), 402, "AI_LIMIT_REACHED")
    ai = client.get("/v1/usage", headers=headers).json()["ai"]
    assert (ai["usedActions"], ai["limitActions"], ai["remainingActions"]) == (2, 2, 0)
    clock.advance(NEXT_MONTH)  # October restores the allowance
    headers = login(client, "jon@example.com")
    assert regenerate(client, headers, project).status_code == 200


def test_regenerating_is_rate_limited_per_minute(client, headers, clock):
    project = ready(client, headers, clock)
    for _ in range(3):
        assert regenerate(client, headers, project).status_code == 200
        clock.advance(4)  # the simulated run finishes; still within the same minute
    assert_error(regenerate(client, headers, project), 429, "SOCIAL_RATE_LIMITED")


def test_failed_requests_are_not_charged(client, database, clock):
    headers = login(client, "jon@example.com")
    project = ready(client, headers, clock)
    assert regenerate(client, headers, project).status_code == 200
    # A second run while the first is active is refused, and must not use an action.
    assert_error(regenerate(client, headers, project), 409, "INVALID_STATE")
    assert client.get("/v1/usage", headers=headers).json()["ai"]["usedActions"] == 1


def test_unlimited_users_have_no_ai_limit(client, headers, database, clock):
    project = ready(client, headers, clock)  # maya: unlimited usage
    limit(database, "maya@example.com", 0, unlimited=True)
    assert regenerate(client, headers, project).status_code == 200
    ai = client.get("/v1/usage", headers=headers).json()["ai"]
    assert ai["limitActions"] is None and ai["usedActions"] == 1


def test_story_scripts_and_previews_use_actions_and_record_tokens(client, app, database):
    headers = login(client, "jon@example.com")
    limit(database, "jon@example.com", 2)
    fake = FakeLLM(sized(70))
    fake.usage = Usage(calls=1, input_tokens=900, output_tokens=300, cost=0.0096)
    fake.usage.models.add("claude-opus-5-5")
    app.state.story.model_factory = lambda: fake
    body = {"topic": "a lighthouse keeper", "genre": "mystery", "targetSeconds": 30}
    story = client.post("/v1/stories", headers=headers, json=body)
    assert story.status_code == 200, story.text
    story_id = story.json()["id"]
    preview = client.post(f"/v1/stories/{story_id}/preview", headers=headers)
    assert preview.status_code == 200, preview.text
    assert_error(
        client.post(f"/v1/stories/{story_id}/preview", headers=headers), 402, "AI_LIMIT_REACHED"
    )
    assert_error(
        client.post("/v1/stories", headers=headers, json={**body, "topic": "another"}),
        402,
        "AI_LIMIT_REACHED",
    )
    tokens = [r for r in rows(database, AiUsageRecord) if not r["counted"]]
    assert [(t["kind"], t["inputTokens"], t["outputTokens"]) for t in tokens] == [
        ("story_script", 900, 300)
    ]
    assert tokens[0]["model"] == "claude-opus-5-5" and tokens[0]["costUsd"] == 0.0096
    ai = client.get("/v1/usage", headers=headers).json()["ai"]
    assert (ai["usedActions"], ai["inputTokens"], ai["outputTokens"]) == (2, 900, 300)


def test_highlight_tokens_are_recorded_even_when_the_answer_fails(database, settings, clock, app):
    from fastapi.testclient import TestClient

    from app.main import create_app

    local = dataclasses.replace(
        settings, processing_mode="local", highlight_model="claude-opus-5-5"
    )
    with TestClient(create_app(database=database, settings=local, clock=clock)) as client:
        headers = login(client, "jon@example.com")
        start(client, headers)
        clock.advance(60)
        fake = FakeLLM(LLMUnavailable("down"), LLMUnavailable("down"))
        fake.usage = Usage(calls=1, input_tokens=5000, output_tokens=1200)
        w = worker(database, local, clock, FakeTranscriber())
        w.highlight_model = lambda: fake
        assert w.run_once()  # transcribe
        assert w.run_once()  # analyze: the model is unavailable
        (record,) = [r for r in rows(database, AiUsageRecord) if r["kind"] == "highlights"]
        assert (record["inputTokens"], record["outputTokens"], record["counted"]) == (
            5000,
            1200,
            False,
        )
        ai = client.get("/v1/usage", headers=headers).json()["ai"]
        assert ai["usedActions"] == 0  # the first analysis is part of the video minutes
        assert ai["inputTokens"] == 5000
