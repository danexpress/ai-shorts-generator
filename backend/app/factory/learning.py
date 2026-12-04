"""The learning loop: what earns, what gets views, and feeding that back into mining.

- Time tracking: a start/stop timer per campaign (one running at a time).
- The report: earnings per hour per campaign (actual payouts where entered, otherwise the
  estimate from views), review and submission approval rates, rejection reasons, and
  average views by hook type, length, caption style, platform and posting hour.
- Patterns: each trait's average views relative to the creator's overall average
  ("lift"). Traits with at least MIN_POSTS posts become prompt guidance for moment mining
  and a small score bonus (at most ±MAX_BONUS points out of 10), and caption styles are
  tried in order of results. Evidence nudges the ranking; it never replaces the brief.
- Campaigns earning less per tracked hour than the creator's threshold (with at least
  MIN_HOURS tracked) are deprioritised: scheduled last, fewer moments rendered.
"""

import math
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from ..campaigns.db_models import CampaignAccountRecord, CampaignPostRecord, CampaignRecord
from ..captions.presets import PRESETS
from ..db_models import RenderRecord
from ..errors import ApiError
from ..social.models import SocialInput
from ..store import oid
from .db_models import (
    AccountLimitRecord,
    FactoryPreferencesRecord,
    PatternWeightRecord,
    ReviewDecisionRecord,
    ScheduleSlotRecord,
    SubmissionRecord,
    VariantRecord,
    WorkSessionRecord,
)
from .metrics import estimated_earnings, latest_views
from .review import REJECT_REASONS

DAY = 86_400_000
MIN_POSTS = 3  # a trait needs this many posts with views before it influences anything
MAX_BONUS = 1.0
MIN_HOURS = 2.0  # tracked hours before a campaign can be deprioritised
PATTERN_DAYS = 90
DIMENSIONS = ("hook_type", "length", "caption_style", "platform", "post_hour")
LABELS = {
    "hook_type": "Hook",
    "length": "Length",
    "caption_style": "Caption style",
    "platform": "Platform",
    "post_hour": "Posting time",
}


def hook_type(text: str) -> str:
    """A rough, explainable class of an on-screen hook line."""
    lowered = (text or "").strip().lower()
    if lowered.endswith("?") or lowered.split(" ", 1)[0] in {
        "what",
        "why",
        "how",
        "who",
        "when",
        "is",
        "are",
        "do",
        "does",
        "can",
        "should",
    }:
        return "question"
    if any(c.isdigit() for c in lowered):
        return "number"
    if lowered.startswith(
        ("how to", "the secret", "the trick", "stop", "don't", "never", "always")
    ):
        return "advice"
    if " you" in f" {lowered}" or lowered.startswith("your"):
        return "direct"
    return "statement"


def length_bucket(seconds: float) -> str:
    for upper, label in ((20, "under 20 s"), (30, "20–30 s"), (45, "30–45 s"), (60, "45–60 s")):
        if seconds < upper:
            return label
    return "60 s+"


def hour_bucket(ms: int, timezone: str = "UTC") -> str:
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    hour = datetime.fromtimestamp(ms / 1000, zone).hour
    for start, label in ((6, "06–10"), (10, "10–14"), (14, "14–18"), (18, "18–22")):
        if start <= hour < start + 4:
            return label
    return "22–06"


# ---------- request models ----------


class TimerStart(SocialInput):
    campaignId: str = Field(min_length=1, max_length=40)


class ViewsEntry(SocialInput):
    views: int = Field(ge=0, le=10_000_000_000)


class PreferencesBody(SocialInput):
    minEarningsPerHour: float | None = Field(default=None, ge=0, le=100_000)


class ReportView(BaseModel):
    days: int
    campaigns: list[dict]
    breakdowns: dict[str, list[dict]]
    rejection_reasons: list[dict]
    review_approval_rate: float | None
    timer: dict | None
    min_earnings_per_hour: float | None
    guidance: list[str]
    posts: list[dict]


class TimerView(BaseModel):
    timer: dict | None


# ---------- facts about posts ----------


def post_facts(db, user_id, since_ms) -> list[dict]:
    facts = []
    for sub in db.scalars(
        select(SubmissionRecord).where(
            SubmissionRecord.user_id == user_id, SubmissionRecord.created_at >= since_ms
        )
    ):
        post = db.get(CampaignPostRecord, sub.campaign_post_id)
        campaign = db.get(CampaignRecord, sub.campaign_id)
        variant = (
            db.scalar(select(VariantRecord).where(VariantRecord.render_id == post.render_id))
            if post
            else None
        )
        render = db.get(RenderRecord, post.render_id) if post else None
        slot = db.get(ScheduleSlotRecord, sub.slot_id) if sub.slot_id else None
        timezone = "UTC"
        account = (
            db.get(CampaignAccountRecord, post.campaign_account_id)
            if post and post.campaign_account_id
            else None
        )
        if slot:
            limit = db.scalar(
                select(AccountLimitRecord).where(
                    AccountLimitRecord.user_id == user_id,
                    AccountLimitRecord.account_key == slot.account_key,
                )
            )
            timezone = limit.timezone if limit else "UTC"
        snapshot = latest_views(db, sub.id)
        views = snapshot.views if snapshot else None
        hook = variant.hook_text if variant else (render.fileName if render else "")
        seconds = (
            (variant.end - variant.start) if variant else (render.durationSec if render else 0)
        )
        style = (
            variant.caption_preset
            if variant
            else ((render.captions or {}).get("preset") if render else None)
        )
        facts.append(
            {
                "submission_id": sub.id,
                "campaign_id": sub.campaign_id,
                "status": sub.status,
                "views": views,
                "retention": snapshot.avg_view_percentage if snapshot else None,
                "estimated": estimated_earnings(views, campaign),
                "payout": sub.payout_usd,
                "hook_type": hook_type(hook) if variant else "unknown",
                "length": length_bucket(seconds),
                "caption_style": style or "none",
                "platform": sub.platform,
                "post_hour": hour_bucket(
                    slot.slot_at if slot else (post.created_at if post else sub.created_at),
                    timezone,
                ),
                "account": account.handle if account else None,
                "live_url": sub.live_url,
                "campaign_name": campaign.name if campaign else "",
                "created_at": sub.created_at,
            }
        )
    return facts


def breakdowns(facts) -> dict[str, list[dict]]:
    with_views = [f for f in facts if f["views"] is not None]
    overall = sum(f["views"] for f in with_views) / len(with_views) if with_views else 0
    result = {}
    for dimension in DIMENSIONS:
        groups = defaultdict(list)
        for f in with_views:
            groups[f[dimension]].append(f["views"])
        rows = [
            {
                "value": value,
                "posts": len(views),
                "avg_views": round(sum(views) / len(views)),
                "lift": round((sum(views) / len(views)) / overall, 2) if overall else None,
            }
            for value, views in groups.items()
        ]
        result[dimension] = sorted(rows, key=lambda r: -r["avg_views"])
    return result


# ---------- what the miner learns ----------


@dataclass
class Learned:
    guidance: list[str] = field(default_factory=list)
    lifts: dict = field(default_factory=dict)  # (dimension, value) -> lift, trusted only

    def bonus(self, hook: str, seconds: float) -> float:
        total = 0.0
        for key in (("hook_type", hook_type(hook)), ("length", length_bucket(seconds))):
            lift = self.lifts.get(key)
            if lift:
                total += 0.5 * max(-1.0, min(1.0, math.log2(lift)))
        return round(max(-MAX_BONUS, min(MAX_BONUS, total)), 3)

    def preset_order(self) -> list[str]:
        ranked = sorted(PRESETS, key=lambda p: -self.lifts.get(("caption_style", p), 1.0))
        return ranked


def refresh_patterns(db, user_id, now) -> list[PatternWeightRecord]:
    facts = post_facts(db, user_id, now - PATTERN_DAYS * DAY)
    db.execute(delete(PatternWeightRecord).where(PatternWeightRecord.user_id == user_id))
    records = []
    for dimension, rows in breakdowns(facts).items():
        for row in rows:
            if row["lift"] is None:
                continue
            record = PatternWeightRecord(
                id=oid("pat"),
                user_id=user_id,
                dimension=dimension,
                value=str(row["value"])[:60],
                posts=row["posts"],
                avg_views=row["avg_views"],
                lift=row["lift"],
                updated_at=now,
            )
            db.add(record)
            records.append(record)
    return records


def learned_for(db, user_id, now) -> Learned:
    learned = Learned()
    trusted = [
        p
        for p in db.scalars(
            select(PatternWeightRecord).where(PatternWeightRecord.user_id == user_id)
        )
        if p.posts >= MIN_POSTS
    ]
    names = {
        "hook_type": "hooks phrased as {} lines",
        "length": "clips {} long",
        "caption_style": "the {} caption style",
        "platform": "posts on {}",
        "post_hour": "posts at {}",
    }
    for p in sorted(trusted, key=lambda p: -abs(math.log2(max(p.lift, 0.01)))):
        learned.lifts[(p.dimension, p.value)] = p.lift
        if p.dimension in ("hook_type", "length") and (p.lift >= 1.25 or p.lift <= 0.8):
            verb = "got" if p.lift >= 1 else "only got"
            learned.guidance.append(
                f"{names[p.dimension].format(p.value).capitalize()} {verb} {p.lift:.1f}× this creator's average views ({p.posts} posts)."
            )
    reasons = defaultdict(int)
    for d in db.scalars(
        select(ReviewDecisionRecord).where(
            ReviewDecisionRecord.user_id == user_id,
            ReviewDecisionRecord.decision == "reject",
            ReviewDecisionRecord.created_at >= now - 30 * DAY,
        )
    ):
        reasons[d.reason] += 1
    common = [
        (REJECT_REASONS.get(r, r), n)
        for r, n in sorted(reasons.items(), key=lambda x: -x[1])
        if n >= 5
    ]
    if common:
        learned.guidance.append(
            "In review this creator most often rejects clips for: "
            + ", ".join(f"{label.lower()} ({n})" for label, n in common[:3])
            + ". Avoid candidates with those problems."
        )
    learned.guidance = learned.guidance[:6]
    return learned


# ---------- time, earnings per hour, deprioritising ----------


def tracked_hours(db, user_id, campaign_id, since, now) -> float:
    total = 0
    for s in db.scalars(
        select(WorkSessionRecord).where(
            WorkSessionRecord.user_id == user_id, WorkSessionRecord.campaign_id == campaign_id
        )
    ):
        start, end = max(s.started_at, since), min(s.ended_at or now, now)
        total += max(0, end - start)
    return total / 3_600_000


def campaign_rows(db, user_id, facts, since, now) -> list[dict]:
    rows = []
    for c in db.scalars(select(CampaignRecord).where(CampaignRecord.user_id == user_id)):
        mine = [f for f in facts if f["campaign_id"] == c.id]
        hours = tracked_hours(db, user_id, c.id, since, now)
        payouts = [f["payout"] for f in mine if f["payout"] is not None]
        estimated = round(sum(f["estimated"] for f in mine), 2)
        earned = round(sum(payouts), 2) if payouts else estimated
        decided = [f for f in mine if f["status"] in ("approved", "rejected")]
        approved = sum(f["status"] == "approved" for f in decided)
        reviews = list(
            db.scalars(
                select(ReviewDecisionRecord.decision).where(
                    ReviewDecisionRecord.user_id == user_id,
                    ReviewDecisionRecord.campaign_id == c.id,
                    ReviewDecisionRecord.created_at >= since,
                    ReviewDecisionRecord.decision.in_(("approve", "reject")),
                )
            )
        )
        rows.append(
            {
                "campaign_id": c.id,
                "campaign_name": c.name,
                "hours": round(hours, 2),
                "posts": len(mine),
                "views": sum(f["views"] or 0 for f in mine),
                "estimated_usd": estimated,
                "paid_usd": round(sum(payouts), 2) if payouts else None,
                "earnings_per_hour": round(earned / hours, 2) if hours >= 0.05 else None,
                "earnings_basis": "paid" if payouts else "estimated",
                "submission_approval_rate": round(approved / len(decided), 2) if decided else None,
                "review_approval_rate": round(reviews.count("approve") / len(reviews), 2)
                if reviews
                else None,
                "deprioritised": False,
            }
        )
    return rows


def deprioritised(db, user_id, now) -> set[str]:
    prefs = db.get(FactoryPreferencesRecord, user_id)
    if not prefs or prefs.min_earnings_per_hour is None:
        return set()
    since = now - 30 * DAY
    facts = post_facts(db, user_id, since)
    return {
        r["campaign_id"]
        for r in campaign_rows(db, user_id, facts, since, now)
        if r["hours"] >= MIN_HOURS and (r["earnings_per_hour"] or 0) < prefs.min_earnings_per_hour
    }


class LearningService:
    def __init__(self, database, clock=time.time):
        self.database, self.clock = database, clock

    def now(self):
        return int(self.clock() * 1000)

    def timer_view(self, db, user_id):
        running = db.scalar(
            select(WorkSessionRecord).where(
                WorkSessionRecord.user_id == user_id, WorkSessionRecord.ended_at.is_(None)
            )
        )
        if not running:
            return None
        campaign = db.get(CampaignRecord, running.campaign_id)
        return {
            "campaign_id": running.campaign_id,
            "campaign_name": campaign.name if campaign else "",
            "started_at": running.started_at,
        }

    def start_timer(self, user_id, campaign_id) -> dict:
        now = self.now()
        with self.database.transaction() as db:
            campaign = db.get(CampaignRecord, campaign_id)
            if not campaign or campaign.user_id != user_id:
                raise ApiError("NOT_FOUND", "Campaign not found.", 404)
            for running in db.scalars(
                select(WorkSessionRecord).where(
                    WorkSessionRecord.user_id == user_id, WorkSessionRecord.ended_at.is_(None)
                )
            ):
                running.ended_at = now  # one timer at a time: switching campaigns stops the last
            db.add(
                WorkSessionRecord(
                    id=oid("work"), user_id=user_id, campaign_id=campaign_id, started_at=now
                )
            )
            db.flush()
            return {"timer": self.timer_view(db, user_id)}

    def stop_timer(self, user_id) -> dict:
        with self.database.transaction() as db:
            for running in db.scalars(
                select(WorkSessionRecord).where(
                    WorkSessionRecord.user_id == user_id, WorkSessionRecord.ended_at.is_(None)
                )
            ):
                running.ended_at = self.now()
            return {"timer": None}

    def set_preferences(self, user_id, body: PreferencesBody) -> dict:
        with self.database.transaction() as db:
            prefs = db.get(FactoryPreferencesRecord, user_id)
            if prefs is None:
                prefs = FactoryPreferencesRecord(user_id=user_id)
                db.add(prefs)
            prefs.min_earnings_per_hour, prefs.updated_at = body.minEarningsPerHour, self.now()
        return self.report(user_id)

    def report(self, user_id, days: int = 7) -> dict:
        now = self.now()
        since = now - days * DAY
        with self.database.transaction() as db:
            refresh_patterns(db, user_id, now)
            db.flush()
            facts = post_facts(db, user_id, since)
            rows = campaign_rows(db, user_id, facts, since, now)
            low = deprioritised(db, user_id, now)
            for row in rows:
                row["deprioritised"] = row["campaign_id"] in low
            decisions = list(
                db.scalars(
                    select(ReviewDecisionRecord).where(
                        ReviewDecisionRecord.user_id == user_id,
                        ReviewDecisionRecord.created_at >= since,
                    )
                )
            )
            reasons = defaultdict(int)
            for d in decisions:
                if d.decision == "reject":
                    reasons[d.reason] += 1
            judged = [d for d in decisions if d.decision in ("approve", "reject")]
            prefs = db.get(FactoryPreferencesRecord, user_id)
            return {
                "days": days,
                "campaigns": sorted(rows, key=lambda r: -(r["earnings_per_hour"] or 0)),
                "breakdowns": breakdowns(facts),
                "rejection_reasons": [
                    {"reason": r, "label": REJECT_REASONS.get(r, r), "count": n}
                    for r, n in sorted(reasons.items(), key=lambda x: -x[1])
                ],
                "review_approval_rate": round(
                    sum(d.decision == "approve" for d in judged) / len(judged), 2
                )
                if judged
                else None,
                "timer": self.timer_view(db, user_id),
                "min_earnings_per_hour": prefs.min_earnings_per_hour if prefs else None,
                "guidance": learned_for(db, user_id, now).guidance,
                "posts": [
                    {
                        k: f[k]
                        for k in (
                            "submission_id",
                            "campaign_name",
                            "platform",
                            "live_url",
                            "views",
                            "retention",
                            "estimated",
                            "payout",
                            "status",
                            "created_at",
                        )
                    }
                    for f in sorted(facts, key=lambda f: -f["created_at"])
                ],
            }


def refresh_all(database, now) -> None:
    """Recompute every creator's patterns (after new metrics arrive)."""
    with database.transaction() as db:
        users = set(db.scalars(select(SubmissionRecord.user_id)))
        for user_id in users:
            refresh_patterns(db, user_id, now)
