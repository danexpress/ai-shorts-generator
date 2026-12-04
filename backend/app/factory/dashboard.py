"""The ops dashboard: clips in each stage, today's spend against the caps, estimated vs
actual earnings, the factory process's heartbeat and recent alerts — plus the morning
summary `make factory` prints when it stops."""

import time

from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ..campaigns.db_models import CampaignRecord
from ..db_models import ProjectRecord
from ..social.models import SocialInput
from .costs import day_of
from .db_models import (
    CostRecord,
    FactoryPreferencesRecord,
    FactoryRunRecord,
    OpsEventRecord,
    ScheduleSlotRecord,
    SourceFileRecord,
    SubmissionRecord,
    VariantRecord,
)
from .guard import resume_renders, status
from .learning import post_facts
from .review import ReviewService

DAY = 86_400_000
ALIVE_MS = 5 * 60_000  # a factory process that passed within this is "running"

STAGES = (
    ("footage_waiting", "Footage waiting"),
    ("mining", "Transcribing and mining"),
    ("renders_queued", "Renders queued"),
    ("qa_pending", "Waiting for QA"),
    ("review_ready", "Ready for review"),
    ("approved_unscheduled", "Approved, not scheduled"),
    ("scheduled", "Scheduled"),
    ("to_submit", "Live, to submit"),
    ("awaiting_payout", "Submitted, awaiting payout"),
    ("paid", "Paid"),
)


class CapsBody(SocialInput):
    dailyAiUsd: float | None = Field(default=None, ge=0, le=10_000)
    dailyGpuUsd: float | None = Field(default=None, ge=0, le=10_000)


class OpsView(BaseModel):
    stages: list[dict]
    budget: dict
    cost_days: list[dict]
    earnings: dict
    runner: dict | None
    alerts: list[dict]


def count(db, query) -> int:
    return int(db.scalar(select(func.count()).select_from(query.subquery())) or 0)


def stage_counts(db, user_id, review) -> dict[str, int]:
    variant = select(VariantRecord.id).where(VariantRecord.user_id == user_id)
    sources = select(SourceFileRecord.id).where(SourceFileRecord.user_id == user_id)
    submissions = select(SubmissionRecord.id).where(SubmissionRecord.user_id == user_id)
    scheduled_renders = select(ScheduleSlotRecord.render_id).where(
        ScheduleSlotRecord.user_id == user_id, ScheduleSlotRecord.status != "canceled"
    )
    busy = select(ProjectRecord.id).where(ProjectRecord.status.in_(("transcribing", "analyzing")))
    return {
        "footage_waiting": count(db, sources.where(SourceFileRecord.status == "waiting")),
        "mining": count(
            db,
            sources.where(
                SourceFileRecord.status == "imported", SourceFileRecord.project_id.in_(busy)
            ),
        ),
        "renders_queued": count(
            db, variant.where(VariantRecord.status.in_(("queued", "rendering")))
        ),
        "qa_pending": count(
            db,
            variant.where(
                VariantRecord.status == "rendered",
                (VariantRecord.qa_status.is_(None)) | (VariantRecord.qa_status == "checking"),
            ),
        ),
        "review_ready": count(db, review.reviewable(db, user_id)),
        "approved_unscheduled": count(
            db,
            variant.where(
                VariantRecord.review_status == "approved",
                VariantRecord.render_id.not_in(scheduled_renders),
            ),
        ),
        "scheduled": count(
            db,
            select(ScheduleSlotRecord.id).where(
                ScheduleSlotRecord.user_id == user_id, ScheduleSlotRecord.status == "scheduled"
            ),
        ),
        "to_submit": count(db, submissions.where(SubmissionRecord.status == "ready")),
        "awaiting_payout": count(
            db,
            submissions.where(
                SubmissionRecord.status.in_(("submitted", "approved", "appealed")),
                SubmissionRecord.payout_usd.is_(None),
            ),
        ),
        "paid": count(db, submissions.where(SubmissionRecord.payout_usd.is_not(None))),
    }


def earnings(db, user_id, now, days=30) -> dict:
    """Estimated (from views) vs actual (entered payouts), per campaign."""
    facts = post_facts(db, user_id, now - days * DAY)
    rows = {}
    for f in facts:
        row = rows.setdefault(
            f["campaign_id"],
            {
                "campaign_id": f["campaign_id"],
                "campaign_name": f["campaign_name"],
                "posts": 0,
                "estimated_usd": 0.0,
                "paid_usd": 0.0,
                "paid_posts": 0,
                "estimated_for_paid_usd": 0.0,
            },
        )
        row["posts"] += 1
        row["estimated_usd"] += f["estimated"]
        if f["payout"] is not None:
            row["paid_usd"] += f["payout"]
            row["paid_posts"] += 1
            row["estimated_for_paid_usd"] += f["estimated"]
    campaigns = []
    for row in rows.values():
        for key in ("estimated_usd", "paid_usd", "estimated_for_paid_usd"):
            row[key] = round(row[key], 2)
        campaigns.append(row)
    total = {
        key: round(sum(r[key] for r in campaigns), 2)
        for key in ("estimated_usd", "paid_usd", "estimated_for_paid_usd")
    }
    # How the estimate compares with what was actually paid, on posts with a payout.
    total["paid_vs_estimate"] = (
        round(total["paid_usd"] / total["estimated_for_paid_usd"], 2)
        if total["estimated_for_paid_usd"]
        else None
    )
    return {
        "days": days,
        "campaigns": sorted(campaigns, key=lambda r: -r["estimated_usd"]),
        "total": total,
    }


def runner_view(db, now) -> dict | None:
    run = db.scalar(select(FactoryRunRecord).order_by(FactoryRunRecord.started_at.desc()).limit(1))
    if run is None:
        return None
    return {
        "started_at": run.started_at,
        "last_pass_at": run.last_pass_at,
        "passes": run.passes,
        "stop_at": run.stop_at,
        "stopped_at": run.stopped_at,
        "last_error": run.last_error,
        "running": run.stopped_at is None
        and run.last_pass_at is not None
        and now - run.last_pass_at < ALIVE_MS,
    }


class OpsService:
    def __init__(self, database, settings, clock=time.time):
        self.database, self.settings, self.clock = database, settings, clock
        self.review = ReviewService(database, settings, clock)

    def now(self):
        return int(self.clock() * 1000)

    def view(self, user_id) -> dict:
        now = self.now()
        with self.database.transaction() as db:
            counts = stage_counts(db, user_id, self.review)
            cost_days = []
            for day, kind_is_ai, amount in db.execute(
                select(CostRecord.day, CostRecord.kind == "ai", func.sum(CostRecord.amount_usd))
                .where(CostRecord.user_id == user_id, CostRecord.created_at >= now - 7 * DAY)
                .group_by(CostRecord.day, CostRecord.kind == "ai")
            ):
                cost_days.append(
                    {
                        "day": day,
                        "kind": "ai" if kind_is_ai else "gpu",
                        "amount_usd": round(amount, 4),
                    }
                )
            alerts = [
                {
                    "id": e.id,
                    "kind": e.kind,
                    "message": e.message,
                    "created_at": e.created_at,
                    "until": e.until,
                    "resolved": e.resolved_at is not None
                    or (e.until is not None and e.until <= now)
                    or (e.kind.startswith("budget_") and e.day != day_of(now)),
                }
                for e in db.scalars(
                    select(OpsEventRecord)
                    .where(
                        (OpsEventRecord.user_id == user_id) | OpsEventRecord.user_id.is_(None),
                        OpsEventRecord.created_at >= now - 7 * DAY,
                    )
                    .order_by(OpsEventRecord.created_at.desc())
                    .limit(50)
                )
            ]
            return {
                "stages": [{"key": k, "label": label, "count": counts[k]} for k, label in STAGES],
                "budget": status(db, self.settings, user_id, now),
                "cost_days": sorted(cost_days, key=lambda r: (r["day"], r["kind"])),
                "earnings": earnings(db, user_id, now),
                "runner": runner_view(db, now),
                "alerts": alerts,
            }

    def set_caps(self, user_id, body: CapsBody) -> dict:
        with self.database.transaction() as db:
            prefs = db.get(FactoryPreferencesRecord, user_id)
            if prefs is None:
                prefs = FactoryPreferencesRecord(user_id=user_id)
                db.add(prefs)
            prefs.daily_ai_cap_usd, prefs.daily_gpu_cap_usd = body.dailyAiUsd, body.dailyGpuUsd
            prefs.updated_at = self.now()
        return self.view(user_id)

    def resume(self, user_id) -> dict:
        with self.database.transaction() as db:
            resume_renders(db, self.now())
        return self.view(user_id)


def morning_summary(database, settings, user_id, clock=time.time) -> str:
    """What the night produced and what's waiting: printed when `make factory` stops."""
    view = OpsService(database, settings, clock).view(user_id)
    counts = {s["key"]: s["count"] for s in view["stages"]}
    with database.transaction() as db:
        names = [
            c.name
            for c in db.scalars(select(CampaignRecord).where(CampaignRecord.user_id == user_id))
        ]
    budget = view["budget"]
    lines = [
        f"Clip Factory — {len(names)} campaign(s)",
        f"Ready for review: {counts['review_ready']} clip(s)"
        + (
            f"; still rendering or checking: {counts['renders_queued'] + counts['qa_pending']}"
            if counts["renders_queued"] + counts["qa_pending"]
            else ""
        ),
        f"Footage waiting: {counts['footage_waiting']}; approved, not scheduled: {counts['approved_unscheduled']}; live posts to submit: {counts['to_submit']}",
        (
            f"Spent today (UTC): AI ${budget['ai']['spent_usd']:.2f} of "
            f"${budget['ai']['cap_usd']:.2f}, GPU ${budget['gpu']['spent_usd']:.2f} of "
            f"${budget['gpu']['cap_usd']:.2f}"
        ),
    ]
    open_alerts = [a for a in view["alerts"] if not a["resolved"]]
    for a in open_alerts[:5]:
        lines.append(f"! {a['message']}")
    return "\n".join(lines)
