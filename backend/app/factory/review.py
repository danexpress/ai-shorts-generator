"""The review queue: moments whose variants passed QA, best score first.

One card per moment shows its QA-passed variants. Approving keeps exactly one variant
(the others become "not chosen", so only one cut of a moment can ever be scheduled);
rejecting drops the whole moment with a quick reason. Deciding again replaces the
earlier decision. Editing changes a variant's hook line or caption style and sends it
back through rendering and QA. Every decision is kept with how long the clip was on
screen, for the learning loop and the 100-clips-in-15-minutes target.
"""

import time
from typing import Literal

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select

from ..campaigns.db_models import CampaignRecord
from ..captions.presets import PRESETS
from ..db_models import RenderRecord
from ..errors import ApiError
from ..social.models import SocialInput
from ..store import oid
from .costs import day_of
from .db_models import MomentRecord, ReviewDecisionRecord, VariantRecord
from .qa import discard_render

REJECT_REASONS = {
    "weak_hook": "Weak hook",
    "unclear": "Needs context / unclear",
    "off_brief": "Off brief",
    "bad_cut": "Bad cut (start or end)",
    "audio": "Audio problem",
    "visual": "Visual problem",
    "boring": "Not interesting",
    "other": "Other",
}


class ReviewVariant(BaseModel):
    id: str
    number: int
    hook_text: str
    caption_preset: str
    duration: float
    url: str


class ReviewItem(BaseModel):
    moment_id: str
    campaign_id: str
    campaign_name: str
    project_id: str
    hook: str
    score: float
    scores: dict
    reason: str
    review_status: str | None
    chosen_variant_id: str | None
    variants: list[ReviewVariant]


class ReviewStats(BaseModel):
    decided_today: int
    approved_today: int
    rejected_today: int
    median_seconds_per_clip: float | None


class ReviewQueue(BaseModel):
    items: list[ReviewItem]
    remaining: int
    reasons: dict[str, str]
    presets: list[str]
    stats: ReviewStats


class ReviewDecisionResult(BaseModel):
    moment_id: str
    review_status: str | None
    stats: ReviewStats


class VariantEditResult(BaseModel):
    variant_id: str
    status: str


class ReviewDecision(SocialInput):
    decision: Literal["approve", "reject"]
    variantId: str | None = Field(default=None, max_length=40)
    reason: str | None = Field(default=None, max_length=30)
    note: str | None = Field(default=None, max_length=500)
    msOnClip: int | None = Field(default=None, ge=0, le=3_600_000)

    @model_validator(mode="after")
    def complete(self):
        if self.decision == "approve" and not self.variantId:
            raise ValueError("Choose the variant to approve")
        if self.decision == "reject" and self.reason not in REJECT_REASONS:
            raise ValueError("Choose a rejection reason")
        return self


class VariantEdit(SocialInput):
    hookText: str | None = Field(default=None, min_length=1, max_length=60)
    captionPreset: str | None = Field(default=None, max_length=40)
    msOnClip: int | None = Field(default=None, ge=0, le=3_600_000)

    @model_validator(mode="after")
    def something(self):
        if self.hookText is None and self.captionPreset is None:
            raise ValueError("Change the hook text or the caption style")
        if self.captionPreset is not None and self.captionPreset not in PRESETS:
            raise ValueError("Unknown caption style")
        return self


class ReviewService:
    def __init__(self, database, settings, clock=time.time):
        self.database, self.settings, self.clock = database, settings, clock

    def now(self):
        return int(self.clock() * 1000)

    def signed(self, render_id: str) -> str:
        from ..routers.media import media_signature

        expires = self.now() // 1000 + 60 * 60
        signature = media_signature(render_id, expires, self.settings.media_signing_key)
        return f"/v1/rendered/{render_id}?expires={expires}&signature={signature}"

    def reviewable(self, db, user_id, campaign_id=None, include_decided=False):
        """Moments with at least one QA-passed, live render, best score first."""
        query = (
            select(MomentRecord)
            .join(VariantRecord, VariantRecord.moment_id == MomentRecord.id)
            .where(
                MomentRecord.user_id == user_id,
                VariantRecord.qa_status == "passed",
                VariantRecord.render_id.is_not(None),
            )
            .group_by(MomentRecord.id)
            .order_by(MomentRecord.score.desc(), MomentRecord.created_at)
        )
        if not include_decided:
            query = query.where(MomentRecord.review_status.is_(None))
        if campaign_id:
            query = query.where(MomentRecord.campaign_id == campaign_id)
        return query

    def item(self, db, moment) -> dict | None:
        now = self.now()
        variants = []
        for v in db.scalars(
            select(VariantRecord)
            .where(VariantRecord.moment_id == moment.id, VariantRecord.qa_status == "passed")
            .order_by(VariantRecord.number)
        ):
            render = db.get(RenderRecord, v.render_id) if v.render_id else None
            if render is None or render.expiresAt <= now:
                continue
            variants.append(
                {
                    "id": v.id,
                    "number": v.number,
                    "hook_text": v.hook_text,
                    "caption_preset": v.caption_preset,
                    "duration": round(v.end - v.start, 2),
                    "url": self.signed(render.id),
                }
            )
        if not variants:
            return None
        campaign = db.get(CampaignRecord, moment.campaign_id)
        chosen = db.scalar(
            select(VariantRecord.id).where(
                VariantRecord.moment_id == moment.id, VariantRecord.review_status == "approved"
            )
        )
        return {
            "moment_id": moment.id,
            "campaign_id": moment.campaign_id,
            "campaign_name": campaign.name if campaign else "",
            "project_id": moment.project_id,
            "hook": moment.hook,
            "score": moment.score,
            "scores": moment.scores,
            "reason": moment.reason,
            "review_status": moment.review_status,
            "chosen_variant_id": chosen,
            "variants": variants,
        }

    def queue(self, user_id, campaign_id=None, limit=30) -> dict:
        with self.database.transaction() as db:
            items = []
            for moment in db.scalars(self.reviewable(db, user_id, campaign_id)):
                if len(items) >= limit:
                    break
                item = self.item(db, moment)
                if item:
                    items.append(item)
            remaining = db.scalar(
                select(func.count()).select_from(
                    self.reviewable(db, user_id, campaign_id).subquery()
                )
            )
            return {
                "items": items,
                "remaining": remaining,
                "reasons": REJECT_REASONS,
                "presets": list(PRESETS),
                "stats": self.stats(db, user_id),
            }

    def stats(self, db, user_id) -> dict:
        today = day_of(self.now())
        decisions = [
            d
            for d in db.scalars(
                select(ReviewDecisionRecord).where(
                    ReviewDecisionRecord.user_id == user_id,
                    ReviewDecisionRecord.created_at >= self.now() - 86_400_000,
                )
            )
            if day_of(d.created_at) == today
        ]
        times = sorted(d.ms_on_clip for d in decisions if d.ms_on_clip is not None)
        median = times[len(times) // 2] / 1000 if times else None
        return {
            "decided_today": sum(d.decision != "edit" for d in decisions),
            "approved_today": sum(d.decision == "approve" for d in decisions),
            "rejected_today": sum(d.decision == "reject" for d in decisions),
            "median_seconds_per_clip": round(median, 1) if median is not None else None,
        }

    def owned_moment(self, db, user_id, moment_id):
        moment = db.get(MomentRecord, moment_id)
        if not moment or moment.user_id != user_id:
            raise ApiError("NOT_FOUND", "Moment not found.", 404)
        return moment

    def decide(self, user_id, moment_id, body: ReviewDecision) -> dict:
        now = self.now()
        with self.database.transaction() as db:
            moment = self.owned_moment(db, user_id, moment_id)
            variants = list(
                db.scalars(select(VariantRecord).where(VariantRecord.moment_id == moment.id))
            )
            if body.decision == "approve":
                chosen = next((v for v in variants if v.id == body.variantId), None)
                if chosen is None or chosen.qa_status != "passed" or not chosen.render_id:
                    raise ApiError(
                        "INVALID_STATE", "Approve a variant of this moment that passed QA.", 409
                    )
                for v in variants:
                    if v.qa_status == "passed":
                        v.review_status = "approved" if v.id == chosen.id else "not_chosen"
                    v.updated_at = now
                moment.review_status = "accepted"
            else:
                for v in variants:
                    if v.qa_status == "passed":
                        v.review_status = "rejected"
                    v.updated_at = now
                moment.review_status = "rejected"
            db.add(
                ReviewDecisionRecord(
                    id=oid("rev"),
                    user_id=user_id,
                    campaign_id=moment.campaign_id,
                    moment_id=moment.id,
                    variant_id=body.variantId if body.decision == "approve" else None,
                    decision=body.decision,
                    reason=body.reason if body.decision == "reject" else None,
                    note=body.note,
                    ms_on_clip=body.msOnClip,
                    created_at=now,
                )
            )
            return {
                "moment_id": moment.id,
                "review_status": moment.review_status,
                "stats": self.stats(db, user_id),
            }

    def edit(self, user_id, variant_id, body: VariantEdit) -> dict:
        """Change a variant's hook line or caption style; it is rendered and QA'd again."""
        now = self.now()
        with self.database.transaction() as db:
            variant = db.get(VariantRecord, variant_id)
            if not variant or variant.user_id != user_id:
                raise ApiError("NOT_FOUND", "Variant not found.", 404)
            if variant.status == "rendering":
                raise ApiError(
                    "INVALID_STATE", "This variant is rendering; try again shortly.", 409
                )
            moment = db.get(MomentRecord, variant.moment_id)
            if body.hookText is not None:
                variant.hook_text = body.hookText.strip()
            if body.captionPreset is not None:
                variant.caption_preset = body.captionPreset
            discard_render(db, self.settings, variant.render_id)
            variant.status, variant.render_id, variant.attempts = "queued", None, 0
            variant.qa_status = variant.qa_reasons = variant.review_status = None
            variant.qa_fixes, variant.error, variant.updated_at = 0, None, now
            # An edit reopens the moment: it comes back to the queue with every cut that
            # passes QA (the edited one once re-rendered), and is decided again.
            moment.review_status = None
            for sibling in db.scalars(
                select(VariantRecord).where(VariantRecord.moment_id == moment.id)
            ):
                sibling.review_status = None
            db.add(
                ReviewDecisionRecord(
                    id=oid("rev"),
                    user_id=user_id,
                    campaign_id=variant.campaign_id,
                    moment_id=variant.moment_id,
                    variant_id=variant.id,
                    decision="edit",
                    note=f"hook={variant.hook_text!r} style={variant.caption_preset}",
                    ms_on_clip=body.msOnClip,
                    created_at=now,
                )
            )
            return {"variant_id": variant.id, "status": variant.status}
