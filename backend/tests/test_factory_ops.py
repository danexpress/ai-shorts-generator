"""Clip Factory phase 6: cost caps and breakers, alerts, the overnight run and the dashboard."""

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from conftest import rows
from test_factory import (  # noqa: F401
    FakeBackend,
    campaign,
    clip_files,
    drop,
    factory_source,
    settings,
)
from test_factory_learning import posted  # noqa: F401
from test_factory_review import queue_ready  # noqa: F401
from test_factory_schedule import approved  # noqa: F401

from app import ops
from app.db_models import UserRecord
from app.factory import __main__ as runner
from app.factory.costs import record_cost
from app.factory.dashboard import morning_summary
from app.factory.db_models import FactoryRunRecord, OpsEventRecord, SourceFileRecord
from app.factory.render import RenderPool

DAY = 86_400


def user_id(database):
    return next(u["id"] for u in rows(database, UserRecord) if u["email"] == "maya@example.com")


def spend(database, clock, kind, amount):
    with database.transaction() as db:
        record_cost(db, user_id(database), "test", kind, amount, int(clock() * 1000))


@pytest.fixture
def alerts(monkeypatch):
    sent = []
    monkeypatch.setattr(
        "app.factory.guard.alert",
        lambda message, level="error", **tags: sent.append((message, tags)),
    )
    monkeypatch.setattr(
        "app.factory.render.alert",
        lambda message, level="error", **tags: sent.append((message, tags)),
    )
    return sent


def test_the_ai_cap_holds_new_footage_until_the_next_day(
    client, headers, database, clock, settings, clip_files, tmp_path, alerts
):
    acme = campaign(client, headers)
    folder = tmp_path / "watch" / "acme"
    folder.mkdir()
    client.post(
        "/v1/factory/folders",
        headers=headers,
        json={"campaignId": acme["id"], "kind": "local", "path": "acme"},
    )
    view = client.put(
        "/v1/factory/ops/caps", headers=headers, json={"dailyAiUsd": 0.5, "dailyGpuUsd": None}
    ).json()
    assert (
        view["budget"]["ai"]["cap_usd"] == 0.5
        and view["budget"]["gpu"]["cap_usd"] == settings.factory_daily_gpu_usd
    )
    spend(database, clock, "ai", 0.6)
    drop(folder, clip_files["a"], "ep.mp4")
    client.post("/v1/factory/scan", headers=headers)
    client.post("/v1/factory/scan", headers=headers)
    assert [s["status"] for s in rows(database, SourceFileRecord)] == ["waiting"]  # not started
    view = client.get("/v1/factory/ops", headers=headers).json()
    assert view["budget"]["ai"]["open"] is True
    assert [a["kind"] for a in view["alerts"]] == ["budget_ai"]  # recorded once
    assert len(alerts) == 1 and "AI budget" in alerts[0][0]
    clock.advance(DAY)  # a new (UTC) day: the breaker closes
    from conftest import login

    headers = login(client)
    client.post("/v1/factory/scan", headers=headers)
    assert [s["status"] for s in rows(database, SourceFileRecord)] == ["imported"]


def test_the_gpu_cap_holds_paid_renders_only(
    client, headers, database, settings, clock, factory_source, alerts
):
    spend(database, clock, "gpu", settings.factory_daily_gpu_usd)
    assert RenderPool(database, settings, clock, FakeBackend()).run() == 0  # paid backend: held
    assert [a[0] for a in alerts] == [
        "Daily GPU budget reached: factory paid renders paused until tomorrow (UTC)"
    ]
    local = FakeBackend()
    local.name = "local"  # free local renders are never held by the GPU cap
    assert RenderPool(database, settings, clock, local).run(limit=1) == 1
    client.put("/v1/factory/ops/caps", headers=headers, json={"dailyGpuUsd": 100})
    assert RenderPool(database, settings, clock, FakeBackend()).run() == 5


def test_repeated_render_failures_pause_renders_until_resumed(
    client, headers, database, settings, clock, factory_source, alerts
):
    one = replace(settings, render_concurrency=1)
    pool = RenderPool(database, one, clock, FakeBackend(fail_first=100))
    assert pool.run() == 5  # five failures in a row open the breaker
    assert pool.claim() is None
    view = client.get("/v1/factory/ops", headers=headers).json()
    assert view["budget"]["renders_paused_until"] == int(clock() * 1000) + 30 * 60_000
    assert any(
        a["kind"] == "renders_paused" and "GPU hiccup" in a["message"] for a in view["alerts"]
    )
    assert "Factory renders paused after repeated failures" in [a[0] for a in alerts]
    assert "Factory variant failed to render" in [a[0] for a in alerts]  # out of retries
    view = client.post("/v1/factory/ops/resume-renders", headers=headers).json()
    assert view["budget"]["renders_paused_until"] is None
    assert RenderPool(database, one, clock, FakeBackend()).run() > 0


def test_dashboard_counts_stages_and_costs(
    client, headers, database, settings, clock, factory_source
):
    stages = {
        s["key"]: s["count"]
        for s in client.get("/v1/factory/ops", headers=headers).json()["stages"]
    }
    assert (
        stages["renders_queued"] == 6
        and stages["qa_pending"] == 0
        and stages["footage_waiting"] == 0
    )
    RenderPool(database, settings, clock, FakeBackend()).run()
    view = client.get("/v1/factory/ops", headers=headers).json()
    stages = {s["key"]: s["count"] for s in view["stages"]}
    assert stages["renders_queued"] == 0 and stages["qa_pending"] == 6
    assert view["budget"]["ai"]["spent_usd"] == pytest.approx(0.0105)
    assert view["budget"]["gpu"]["spent_usd"] == pytest.approx(0.024)
    assert {d["kind"] for d in view["cost_days"]} == {"ai", "gpu"}
    assert view["runner"] is None  # `make factory` hasn't run


def test_dashboard_compares_estimated_and_actual_earnings(client, headers, database, posted):
    first, second = posted.submissions
    client.post(
        f"/v1/factory/submissions/{first}/views", headers=headers, json={"views": 20_000}
    )  # est. $40
    client.post(
        f"/v1/factory/submissions/{second}/views", headers=headers, json={"views": 5_000}
    )  # est. $10
    client.patch(
        f"/v1/factory/submissions/{first}",
        headers=headers,
        json={"status": "approved", "payoutUsd": 30},
    )
    view = client.get("/v1/factory/ops", headers=headers).json()
    total = view["earnings"]["total"]
    assert total["estimated_usd"] == 50 and total["paid_usd"] == 30
    assert total["estimated_for_paid_usd"] == 40 and total["paid_vs_estimate"] == 0.75
    stages = {s["key"]: s["count"] for s in view["stages"]}
    assert stages["paid"] == 1 and stages["to_submit"] == 1


def test_the_overnight_loop_records_a_heartbeat_survives_crashes_and_stops_on_time(
    client, database, monkeypatch
):
    now = [1_000.0]
    calls, reported = [], []

    def fake_pass(*parts):
        calls.append(now[0])
        if len(calls) == 1:
            raise RuntimeError("disk full")
        return False

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(runner, "run_once", fake_pass)
    monkeypatch.setattr(runner, "report_exception", lambda exc, **tags: reported.append(str(exc)))
    run_id = runner.run_loop(
        database, (), stop_ms=(1_000 + 150) * 1000, clock=lambda: now[0], sleep=sleep
    )
    assert len(calls) == 3  # passes at 0, 60 and 120 s; stopped at 150 s
    assert reported == ["disk full"]
    (run,) = [r for r in rows(database, FactoryRunRecord) if r["id"] == run_id]
    assert run["passes"] == 3 and run["last_error"] == "RuntimeError: disk full"
    assert run["stopped_at"] == 1_150_000
    assert [e["kind"] for e in rows(database, OpsEventRecord)] == ["crash"]


def test_stop_time_is_the_next_occurrence():
    evening = datetime(2026, 12, 4, 22, 30, tzinfo=UTC)
    assert runner.stop_time("07:00", evening) == datetime(2026, 12, 5, 7, 0, tzinfo=UTC)
    assert runner.stop_time("23:00", evening) == datetime(2026, 12, 4, 23, 0, tzinfo=UTC)
    assert runner.stop_time("", evening) is None
    with pytest.raises(SystemExit):
        runner.stop_time("7am", evening)


def test_morning_summary_says_what_is_ready(
    database, settings, clock, factory_source, client, headers
):
    text = morning_summary(database, settings, user_id(database), clock)
    assert "Ready for review: 0 clip(s); still rendering or checking: 6" in text
    assert "Spent today (UTC): AI $0.01 of $5.00" in text


def test_alerts_carry_no_personal_data(monkeypatch):
    import sentry_sdk

    started, captured = {}, []
    monkeypatch.setattr(sentry_sdk, "init", lambda **kwargs: started.update(kwargs))
    monkeypatch.setattr(sentry_sdk, "set_tag", lambda *a: None)
    monkeypatch.setattr(
        sentry_sdk, "capture_message", lambda message, level=None: captured.append((message, level))
    )
    monkeypatch.setattr(ops, "_enabled", False)
    assert ops.init_alerts(SimpleNamespace(sentry_dsn="", app_env="test"), "factory") is False
    assert ops.init_alerts(
        SimpleNamespace(sentry_dsn="https://key@sentry.example/1", app_env="test"), "factory"
    )
    assert started["send_default_pii"] is False and started["max_request_body_size"] == "never"
    ops.alert("Factory mining failed", job="job_1")
    assert captured == [("Factory mining failed", "error")]
    monkeypatch.setattr(ops, "_enabled", False)
