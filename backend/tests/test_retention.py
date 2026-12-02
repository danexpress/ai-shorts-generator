"""Retention runs on a schedule, not only when someone calls the API."""

import time
from dataclasses import replace

from conftest import login, ready, record
from fastapi.testclient import TestClient

from app.db_models import ProjectRecord, RenderRecord
from app.main import create_app
from app.retention import run_retention, start_retention

DAY = 86_400


def render_one(client, headers, clock, monkeypatch):
    from app.routers import renders

    monkeypatch.setattr(
        renders, "render_short", lambda source, destination, *a, **k: destination.write_bytes(b"v")
    )
    project = ready(client, headers, clock)
    clip = client.get(f"/v1/projects/{project}/clips", headers=headers).json()["clips"][0]
    result = client.post(
        f"/v1/projects/{project}/render", headers=headers, json={"clipId": clip["id"]}
    )
    assert result.status_code == 200, result.text
    return result.json()["id"]


def test_run_retention_deletes_expired_sources_and_renders(
    client, headers, clock, database, settings, monkeypatch
):
    render_id = render_one(client, headers, clock, monkeypatch)
    stored = record(database, RenderRecord, render_id)
    render_file = settings.media_dir / "renders" / stored["storedName"]
    project = stored["projectId"]  # processed: its source is kept for 24 hours
    source_file = next((settings.media_dir / "sources").glob(f"{project}.*"))
    assert render_file.exists() and source_file.exists()

    clock.advance(8 * DAY)  # no API requests from here on
    run_retention(database, settings, clock)
    assert not render_file.exists()
    assert record(database, RenderRecord, render_id) is None
    assert not source_file.exists()
    assert record(database, ProjectRecord, project)["sourceExpired"] is True


def test_the_api_cleans_up_on_a_schedule_without_traffic(database, settings, clock, monkeypatch):
    fast = replace(settings, retention_interval_seconds=0.05)
    with TestClient(create_app(database=database, settings=fast, clock=clock)) as client:
        headers = login(client)
        render_id = render_one(client, headers, clock, monkeypatch)
        stored = record(database, RenderRecord, render_id)["storedName"]
        render_file = fast.media_dir / "renders" / stored
        assert render_file.exists()
        clock.advance(8 * DAY)
        deadline = time.monotonic() + 5
        while render_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)  # no requests: only the background loop can delete it
        assert not render_file.exists()
        assert record(database, RenderRecord, render_id) is None


def test_a_zero_interval_turns_the_schedule_off(settings, database, clock):
    assert start_retention(database, replace(settings, retention_interval_seconds=0), clock) is None
