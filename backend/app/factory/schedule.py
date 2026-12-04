"""Scheduling approved cuts, manual bundles, submissions, the daily digest and budgets.

Rules enforced here (and tested):
- every posting account needs saved limits (daily cap, minimum spacing, a posting window
  in its time zone) before anything is scheduled on it; limits count every campaign's
  posts on that account;
- every slot passes the Clipper Mode posting gate (brief, mapped account, duplicates,
  repost limit) before it is created;
- the platform API is used only where it posts publicly for this app (YouTube once
  verified, TikTok once audited and with the creator's saved auto-post consent, X,
  Instagram) and never for pre-approval campaigns; everything else is a manual bundle
  (MP4 + caption + checklist) whose live URL the creator pastes back;
- campaigns running low on budget get first pick of slots; a used-up budget isn't scheduled.
"""

import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select

from ..campaigns.db_models import CampaignAccountRecord, CampaignPostRecord, CampaignRecord
from ..campaigns.gate import campaign_view, caption_for, require_post
from ..campaigns.models import CampaignPostRequest
from ..db_models import RenderRecord
from ..errors import ApiError
from ..social.db_models import AutopostSettings, PublishJob, SocialAccount
from ..social.models import SocialInput, SocialPlatform, SocialPublishRequest
from ..store import oid
from .db_models import (
    AccountLimitRecord,
    MomentRecord,
    ScheduleSlotRecord,
    SubmissionRecord,
    VariantRecord,
)

MINUTE = 60_000
LEAD = 15 * MINUTE  # earliest slot from now
STEP = 5 * MINUTE  # slots fall on 5-minute marks
DEFAULT_LIMITS = {
    "daily_cap": 3,
    "min_spacing_minutes": 180,
    "window_start": "08:00",
    "window_end": "22:00",
}
ACTIVE = ("scheduled", "posted")
NAMES = {"youtube": "YouTube", "tiktok": "TikTok", "x": "X", "instagram": "Instagram"}


# ---------- request/response models ----------


class AccountLimitBody(SocialInput):
    platform: SocialPlatform
    socialAccountId: str | None = Field(default=None, max_length=40)
    handle: str | None = Field(default=None, max_length=200)
    dailyCap: int = Field(ge=1, le=25)
    minSpacingMinutes: int = Field(ge=15, le=24 * 60)
    windowStart: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    windowEnd: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    timezone: str = Field(min_length=1, max_length=64)

    @field_validator("timezone")
    @classmethod
    def zone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Unknown timezone") from None
        return value

    @model_validator(mode="after")
    def sane(self):
        if bool(self.socialAccountId) == bool(self.handle and self.handle.strip()):
            raise ValueError("Give either a connected account or a handle")
        if self.windowEnd <= self.windowStart:
            raise ValueError("The posting window must end after it starts")
        return self


class PostingAccountView(BaseModel):
    account_key: str
    platform: SocialPlatform
    label: str
    social_account_id: str | None
    handle: str | None
    campaigns: list[str]
    limits: dict | None  # null = not set yet: nothing is scheduled on this account
    suggested: dict


class PlanRequest(SocialInput):
    horizonDays: int = Field(default=3, ge=1, le=14)
    campaignId: str | None = Field(default=None, max_length=40)


class SlotView(BaseModel):
    id: str
    campaign_id: str
    campaign_name: str
    campaign_url: str | None
    account_label: str
    platform: SocialPlatform
    variant_id: str
    render_id: str
    slot_at: int
    method: str
    caption: str
    status: str
    live_url: str | None
    note: str | None


class PlanResult(BaseModel):
    scheduled: list[SlotView]
    skipped: list[dict]


class BundleView(BaseModel):
    slot: SlotView
    downloadUrl: str
    filename: str
    checklist: list[str]


class LiveUrlBody(SocialInput):
    liveUrl: str = Field(min_length=10, max_length=2000)


class SubmissionView(BaseModel):
    id: str
    campaign_id: str
    campaign_name: str
    campaign_url: str | None
    platform: SocialPlatform
    live_url: str
    status: str
    submitted_at: int | None
    rejection_reason: str | None
    payout_usd: float | None
    created_at: int


class SubmissionUpdate(SocialInput):
    status: str = Field(pattern="^(ready|submitted|approved|rejected|appealed)$")
    rejectionReason: str | None = Field(default=None, max_length=1000)
    payoutUsd: float | None = Field(default=None, ge=0, le=1_000_000)


class BudgetBody(SocialInput):
    remainingUsd: float | None = Field(default=None, ge=0, le=10_000_000)
    alertBelowUsd: float | None = Field(default=None, ge=0, le=10_000_000)


class BudgetAlert(BaseModel):
    campaign_id: str
    campaign_name: str
    remaining_usd: float
    alert_below_usd: float | None
    used_up: bool


class ScheduleOverview(BaseModel):
    upcoming: list[SlotView]
    bundles_due: list[SlotView]
    ready_to_submit: list[SubmissionView]
    budget_alerts: list[BudgetAlert]
    approved_waiting: int


class Digest(BaseModel):
    day: str
    text: str
    bundles_due: list[SlotView]
    ready_to_submit: list[SubmissionView]
    budget_alerts: list[BudgetAlert]


# ---------- helpers ----------


def account_key(account: CampaignAccountRecord) -> str:
    if account.social_account_id:
        return f"social:{account.social_account_id}"
    return f"handle:{account.platform}:{account.handle.strip().lower()}"


def local(ms: int, zone: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(ms / 1000, zone)


def at(day, hhmm: str, zone: ZoneInfo) -> int:
    hour, minute = map(int, hhmm.split(":"))
    return int(datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone).timestamp() * 1000)


def free_slot(limit, taken: list[int], after: int, until: int) -> int | None:
    """Earliest time >= `after` inside the account's window, under its daily cap and at
    least the minimum spacing from every other post on it."""
    zone = ZoneInfo(limit.timezone)
    spacing = limit.min_spacing_minutes * MINUTE
    day = local(after, zone).date()
    while True:
        start, end = at(day, limit.window_start, zone), at(day, limit.window_end, zone)
        if start > until:
            return None
        same_day = [t for t in taken if local(t, zone).date() == day]
        if len(same_day) < limit.daily_cap:
            t = max(start, after)
            t = -(-t // STEP) * STEP
            while t <= end:
                close = [x for x in taken if abs(x - t) < spacing]
                if not close:
                    return t if t <= until else None
                t = -(-(max(close) + spacing) // STEP) * STEP
        day += timedelta(days=1)


def platform_copy(platform: str, hook: str, campaign: dict) -> tuple[dict, str]:
    """Platform fields built from the hook line and the brief's required elements."""
    disclosure = campaign.get("disclosure_text") or ""
    in_caption = campaign.get("disclosure_placement") in ("caption", "both") and disclosure
    lines = [disclosure] if in_caption else []
    lines.append(hook)
    lines += campaign.get("required_text") or []
    extras = (campaign.get("required_mentions") or []) + (campaign.get("required_links") or [])
    if extras:
        lines.append(" ".join(extras))
    body = "\n".join(line for line in lines if line)
    tags = list(campaign.get("required_hashtags") or [])
    if platform == "youtube":
        if "#Shorts" not in tags and len(tags) < 5:
            tags.append("#Shorts")
        metadata = {
            "title": hook[:100],
            "description": body + ("\n" + " ".join(tags[5:]) if tags[5:] else ""),
            "hashtags": tags[:5],
        }
    elif platform == "tiktok":
        metadata = {
            "caption": body + (" " + " ".join(tags[5:]) if tags[5:] else ""),
            "hashtags": tags[:5],
        }
    elif platform == "instagram":
        metadata = {"caption": body, "hashtags": tags[:30]}
    else:
        text = (body + " " + " ".join(tags)).strip()
        weight = sum(1 if ord(c) <= 0x10FF else 2 for c in text)
        if weight > 280:
            raise ApiError(
                "CAPTION_TOO_LONG",
                "The brief's required caption doesn't fit X's 280 characters.",
                422,
            )
        metadata = {"text": text}
    return metadata, caption_for(platform, metadata)


def slot_view(db, slot) -> dict:
    campaign = db.get(CampaignRecord, slot.campaign_id)
    account = db.get(CampaignAccountRecord, slot.campaign_account_id)
    return {
        "id": slot.id,
        "campaign_id": slot.campaign_id,
        "campaign_name": campaign.name if campaign else "",
        "campaign_url": campaign.url if campaign else None,
        "account_label": f"{NAMES[slot.platform]} · {account.handle if account else 'removed account'}",
        "platform": slot.platform,
        "variant_id": slot.variant_id,
        "render_id": slot.render_id,
        "slot_at": slot.slot_at,
        "method": slot.method,
        "caption": slot.caption,
        "status": slot.status,
        "live_url": slot.live_url,
        "note": slot.note,
    }


def submission_view(db, submission) -> dict:
    campaign = db.get(CampaignRecord, submission.campaign_id)
    return {
        **{
            k: getattr(submission, k)
            for k in (
                "id",
                "campaign_id",
                "platform",
                "live_url",
                "status",
                "submitted_at",
                "rejection_reason",
                "payout_usd",
                "created_at",
            )
        },
        "campaign_name": campaign.name if campaign else "",
        "campaign_url": campaign.url if campaign else None,
    }


def budget_alerts(db, user_id) -> list[dict]:
    alerts = []
    for c in db.scalars(select(CampaignRecord).where(CampaignRecord.user_id == user_id)):
        if c.budget_remaining_usd is None or c.status in ("ended",):
            continue
        used_up = c.budget_remaining_usd <= 0
        low = (
            c.budget_alert_below_usd is not None
            and c.budget_remaining_usd <= c.budget_alert_below_usd
        )
        if used_up or low:
            alerts.append(
                {
                    "campaign_id": c.id,
                    "campaign_name": c.name,
                    "remaining_usd": c.budget_remaining_usd,
                    "alert_below_usd": c.budget_alert_below_usd,
                    "used_up": used_up,
                }
            )
    return sorted(alerts, key=lambda a: a["remaining_usd"])


# ---------- the service ----------


class ScheduleService:
    def __init__(self, database, settings, publishing, campaigns, clock=time.time):
        self.database, self.settings, self.clock = database, settings, clock
        self.publishing, self.campaigns = publishing, campaigns

    def now(self):
        return int(self.clock() * 1000)

    # ----- limits -----

    def posting_accounts(self, user_id) -> list[dict]:
        with self.database.transaction() as db:
            found = {}
            for account in db.scalars(
                select(CampaignAccountRecord).where(CampaignAccountRecord.user_id == user_id)
            ):
                key = account_key(account)
                entry = found.setdefault(
                    key,
                    {
                        "account_key": key,
                        "platform": account.platform,
                        "label": account.handle,
                        "social_account_id": account.social_account_id,
                        "handle": None if account.social_account_id else account.handle,
                        "campaigns": [],
                    },
                )
                campaign = db.get(CampaignRecord, account.campaign_id)
                if campaign:
                    entry["campaigns"].append(campaign.name)
            for entry in found.values():
                limit = db.scalar(
                    select(AccountLimitRecord).where(
                        AccountLimitRecord.user_id == user_id,
                        AccountLimitRecord.account_key == entry["account_key"],
                    )
                )
                entry["limits"] = (
                    {
                        k: getattr(limit, k)
                        for k in (
                            "daily_cap",
                            "min_spacing_minutes",
                            "window_start",
                            "window_end",
                            "timezone",
                        )
                    }
                    if limit
                    else None
                )
                entry["suggested"] = DEFAULT_LIMITS
            return sorted(found.values(), key=lambda e: (e["platform"], e["label"].lower()))

    def save_limits(self, user_id, body: AccountLimitBody) -> list[dict]:
        if body.socialAccountId:
            with self.database.transaction() as db:
                account = db.get(SocialAccount, body.socialAccountId)
                if not account or account.user_id != user_id or account.platform != body.platform:
                    raise ApiError("NOT_FOUND", "Connected account not found.", 404)
                key, label = (
                    f"social:{account.id}",
                    account.label or account.username or account.account_name,
                )
        else:
            handle = body.handle.strip()
            key, label = f"handle:{body.platform}:{handle.lower()}", handle
        with self.database.transaction() as db:
            record = db.scalar(
                select(AccountLimitRecord).where(
                    AccountLimitRecord.user_id == user_id, AccountLimitRecord.account_key == key
                )
            )
            if record is None:
                record = AccountLimitRecord(id=oid("alim"), user_id=user_id, account_key=key)
                db.add(record)
            record.platform, record.label = body.platform, label
            record.daily_cap, record.min_spacing_minutes = body.dailyCap, body.minSpacingMinutes
            record.window_start, record.window_end = body.windowStart, body.windowEnd
            record.timezone, record.updated_at = body.timezone, self.now()
        return self.posting_accounts(user_id)

    # ----- planning -----

    def taken_times(self, db, user_id, key) -> list[int]:
        times = [
            s.slot_at
            for s in db.scalars(
                select(ScheduleSlotRecord).where(
                    ScheduleSlotRecord.user_id == user_id,
                    ScheduleSlotRecord.account_key == key,
                    ScheduleSlotRecord.status.in_(ACTIVE),
                )
            )
        ]
        slot_posts = set(
            db.scalars(
                select(ScheduleSlotRecord.campaign_post_id).where(
                    ScheduleSlotRecord.user_id == user_id,
                    ScheduleSlotRecord.campaign_post_id.is_not(None),
                )
            )
        )
        for account in db.scalars(
            select(CampaignAccountRecord).where(CampaignAccountRecord.user_id == user_id)
        ):
            if account_key(account) != key:
                continue
            for post in db.scalars(
                select(CampaignPostRecord).where(
                    CampaignPostRecord.campaign_account_id == account.id
                )
            ):
                if post.id in slot_posts:
                    continue  # already counted as its slot
                job = db.get(PublishJob, post.publish_job_id) if post.publish_job_id else None
                if post.method == "api" and (job is None or job.status == "failed"):
                    continue
                times.append((job.scheduled_at or job.created_at) if job else post.created_at)
        return times

    def api_allowed(self, db, user_id, account, campaign) -> tuple[bool, str | None]:
        if campaign.pre_approval:
            return False, "The brief needs pre-approval, so this is posted by hand."
        if not account.social_account_id:
            return False, None
        social = db.get(SocialAccount, account.social_account_id)
        settings = self.publishing.accounts.settings
        if not social or social.status != "connected":
            return False, "The connected account needs reconnecting; post this by hand."
        if account.platform == "youtube" and not settings.youtube_verified:
            return (
                False,
                "YouTube posts privately until Google verifies the app; post this by hand.",
            )
        if account.platform == "tiktok":
            if not settings.tiktok_audited:
                return (
                    False,
                    "TikTok posts privately until TikTok audits the app; post this by hand.",
                )
            options = (
                db.get(AutopostSettings, user_id) or AutopostSettings(options={})
            ).options or {}
            if not (options.get("tiktok") or {}).get("consent"):
                return False, "Save TikTok consent in posting settings to post through the API."
        return True, None

    def plan(self, user_id, body: PlanRequest) -> dict:
        now = self.now()
        until = now + body.horizonDays * 86_400_000
        scheduled, skipped, api_jobs = [], [], []
        with self.database.transaction() as db:
            busy = set(
                db.scalars(
                    select(ScheduleSlotRecord.variant_id).where(
                        ScheduleSlotRecord.user_id == user_id, ScheduleSlotRecord.status.in_(ACTIVE)
                    )
                )
            )
            query = (
                select(VariantRecord, MomentRecord)
                .join(MomentRecord, MomentRecord.id == VariantRecord.moment_id)
                .where(VariantRecord.user_id == user_id, VariantRecord.review_status == "approved")
            )
            if body.campaignId:
                query = query.where(VariantRecord.campaign_id == body.campaignId)
            candidates = [(v, m) for v, m in db.execute(query) if v.id not in busy]
            campaigns = {
                c.id: c
                for c in db.scalars(select(CampaignRecord).where(CampaignRecord.user_id == user_id))
            }
            low = {a["campaign_id"] for a in budget_alerts(db, user_id) if not a["used_up"]}
            from .learning import deprioritised

            slow = deprioritised(db, user_id, now)  # below the earnings-per-hour threshold
            candidates.sort(
                key=lambda vm: (
                    vm[1].campaign_id in slow,
                    vm[1].campaign_id not in low,
                    -vm[1].score,
                )
            )
            limits = {
                r.account_key: r
                for r in db.scalars(
                    select(AccountLimitRecord).where(AccountLimitRecord.user_id == user_id)
                )
            }
            taken = {}
            for variant, moment in candidates:
                campaign = campaigns.get(variant.campaign_id)

                def skip(reason, variant=variant):
                    skipped.append(
                        {"variant_id": variant.id, "hook": variant.hook_text, "reason": reason}
                    )

                if campaign is None or campaign.status != "active":
                    skip("The campaign isn't active.")
                    continue
                if campaign.budget_remaining_usd is not None and campaign.budget_remaining_usd <= 0:
                    skip("The campaign's budget is used up.")
                    continue
                view = campaign_view(db, campaign)
                allowed = view["allowed_platforms"]
                accounts = [
                    a
                    for a in db.scalars(
                        select(CampaignAccountRecord).where(
                            CampaignAccountRecord.campaign_id == campaign.id
                        )
                    )
                    if not allowed or a.platform in allowed
                ]
                if not accounts:
                    skip("Map an account allowed by the brief to this campaign.")
                    continue
                best, missing = None, []
                for account in accounts:
                    key = account_key(account)
                    limit = limits.get(key)
                    if limit is None:
                        missing.append(account.handle)
                        continue
                    if key not in taken:
                        taken[key] = self.taken_times(db, user_id, key)
                    slot = free_slot(limit, taken[key], now + LEAD, until)
                    if slot is not None and (best is None or slot < best[0]):
                        best = (slot, account, key)
                if best is None:
                    skip(
                        f"Set posting limits for {', '.join(missing)} first."
                        if missing and len(missing) == len(accounts)
                        else f"No free slot in the next {body.horizonDays} day(s) within the accounts' caps, spacing and windows."
                    )
                    continue
                slot_at, account, key = best
                try:
                    metadata, caption = platform_copy(account.platform, variant.hook_text, view)
                    require_post(
                        db,
                        user_id,
                        variant.render_id,
                        account.platform,
                        caption,
                        campaign_account_id=account.id,
                    )
                except ApiError as exc:
                    skip(exc.message)
                    continue
                api, note = self.api_allowed(db, user_id, account, campaign)
                slot = ScheduleSlotRecord(
                    id=oid("slot"),
                    user_id=user_id,
                    campaign_id=campaign.id,
                    campaign_account_id=account.id,
                    account_key=key,
                    platform=account.platform,
                    variant_id=variant.id,
                    render_id=variant.render_id,
                    slot_at=slot_at,
                    method="api" if api else "manual",
                    caption=caption,
                    metadata_json=metadata,
                    status="scheduled",
                    note=note,
                    created_at=now,
                    updated_at=now,
                )
                db.add(slot)
                taken[key].append(slot_at)
                self.publishing.keep_render(db, variant.render_id, slot_at)
                if api:
                    api_jobs.append(
                        (
                            slot.id,
                            variant.render_id,
                            account.platform,
                            account.social_account_id,
                            metadata,
                            slot_at,
                        )
                    )
                scheduled.append(slot.id)
        for job in api_jobs:
            self.schedule_api(user_id, *job)
        with self.database.transaction() as db:
            views = [slot_view(db, db.get(ScheduleSlotRecord, s)) for s in scheduled]
        return {"scheduled": views, "skipped": skipped}

    def schedule_api(
        self, user_id, slot_id, render_id, platform, social_account_id, metadata, slot_at
    ):
        """Hand an API slot to the publish worker as a scheduled post (gate runs again)."""
        with self.database.transaction() as db:
            options = (
                db.get(AutopostSettings, user_id) or AutopostSettings(options={})
            ).options or {}
        extra = {
            "youtube": {
                "visibility": "public",
                "made_for_kids": False,
                **(options.get("youtube") or {}),
            },
            "tiktok": {**(options.get("tiktok") or {})},
            "instagram": {"share_to_feed": True},
        }.get(platform, {})
        if platform == "youtube":
            extra["visibility"] = "public"
        try:
            request = SocialPublishRequest(
                targets=[
                    {
                        "platform": platform,
                        "social_account_id": social_account_id,
                        platform: {**metadata, **extra},
                    }
                ],
                approved=True,
                scheduled_at=datetime.fromtimestamp(slot_at / 1000, UTC),
            )
            batch = self.publishing.start(user_id, render_id, request, f"slot-{slot_id}")
            batch_id, note = batch["id"], None
        except (ApiError, ValueError) as exc:
            batch_id = None
            note = f"API scheduling failed ({getattr(exc, 'message', str(exc))[:200]}); post this by hand."
        with self.database.transaction() as db:
            slot = db.get(ScheduleSlotRecord, slot_id)
            slot.publish_batch_id = batch_id
            if batch_id is None:
                slot.method, slot.note = "manual", note
            slot.updated_at = self.now()

    # ----- after posting -----

    def sync(self) -> int:
        """Bring API slots up to date with their publish jobs; returns how many changed."""
        changed = 0
        with self.database.transaction() as db:
            for slot in db.scalars(
                select(ScheduleSlotRecord).where(
                    ScheduleSlotRecord.method == "api",
                    ScheduleSlotRecord.status == "scheduled",
                    ScheduleSlotRecord.publish_batch_id.is_not(None),
                )
            ):
                job = db.scalar(
                    select(PublishJob).where(PublishJob.publish_batch_id == slot.publish_batch_id)
                )
                if job is None:
                    slot.status, slot.note = "canceled", "The scheduled post was canceled."
                elif job.status == "published":
                    post = db.scalar(
                        select(CampaignPostRecord).where(
                            CampaignPostRecord.publish_job_id == job.id
                        )
                    )
                    slot.status, slot.live_url = "posted", job.platform_post_url
                    slot.campaign_post_id = post.id if post else None
                    if post and job.platform_post_url:
                        self.add_submission(db, slot, post.id, job.platform_post_url)
                elif job.status == "failed":
                    slot.status, slot.note = "failed", job.error_message_safe or job.error_code
                else:
                    continue
                slot.updated_at = self.now()
                changed += 1
        return changed

    def add_submission(self, db, slot, post_id, live_url):
        if db.scalar(
            select(SubmissionRecord.id).where(SubmissionRecord.campaign_post_id == post_id)
        ):
            return
        db.add(
            SubmissionRecord(
                id=oid("sub"),
                user_id=slot.user_id,
                campaign_id=slot.campaign_id,
                campaign_post_id=post_id,
                slot_id=slot.id,
                platform=slot.platform,
                live_url=live_url,
                status="ready",
                created_at=self.now(),
                updated_at=self.now(),
            )
        )

    def owned_slot(self, db, user_id, slot_id):
        slot = db.get(ScheduleSlotRecord, slot_id)
        if not slot or slot.user_id != user_id:
            raise ApiError("NOT_FOUND", "Scheduled post not found.", 404)
        return slot

    def bundle(self, user_id, slot_id) -> dict:
        from ..routers.media import media_signature

        with self.database.transaction() as db:
            slot = self.owned_slot(db, user_id, slot_id)
            render = db.get(RenderRecord, slot.render_id)
            if render is None or render.expiresAt <= self.now():
                raise ApiError("ASSET_EXPIRED", "This render has expired.", 410)
            campaign = db.get(CampaignRecord, slot.campaign_id)
            account = db.get(CampaignAccountRecord, slot.campaign_account_id)
            when = datetime.fromtimestamp(slot.slot_at / 1000, UTC).strftime("%Y-%m-%d %H:%M UTC")
            checklist = [
                f"Post from {NAMES[slot.platform]} account {account.handle if account else '?'} at about {when}.",
                "Upload this MP4 unchanged (re-editing makes it a different clip).",
                "Paste the caption exactly as given; it has every element the brief requires.",
            ]
            if render.disclosure:
                checklist.append(
                    f'The on-screen disclosure "{render.disclosure["text"]}" is burned in for the first {render.disclosure["end"]:g} s.'
                )
            if campaign and campaign.pre_approval:
                checklist.insert(0, "Get the clip pre-approved by the campaign before posting.")
            if campaign and campaign.banned_styles:
                checklist.append("Check it avoids: " + campaign.banned_styles)
            checklist.append(
                "Paste the live post link back here so it's logged and ready to submit."
            )
            expires = self.now() // 1000 + 60 * 60
            signature = media_signature(render.id, expires, self.settings.media_signing_key)
            return {
                "slot": slot_view(db, slot),
                "downloadUrl": f"/v1/rendered/{render.id}?expires={expires}&signature={signature}&download=true",
                "filename": render.fileName,
                "checklist": checklist,
            }

    def record_live(self, user_id, slot_id, body: LiveUrlBody) -> dict:
        """A manual slot was posted: log it through the Clipper Mode gate, ready to submit."""
        with self.database.transaction() as db:
            slot = self.owned_slot(db, user_id, slot_id)
            if slot.method != "manual" or slot.status != "scheduled":
                raise ApiError("INVALID_STATE", "Only a scheduled manual post can be logged.", 409)
            campaign_id, request = (
                slot.campaign_id,
                CampaignPostRequest(
                    renderId=slot.render_id,
                    campaignAccountId=slot.campaign_account_id,
                    caption=slot.caption,
                    liveUrl=body.liveUrl,
                ),
            )
        post = self.campaigns.record_manual_post(user_id, campaign_id, request)
        with self.database.transaction() as db:
            slot = db.get(ScheduleSlotRecord, slot_id)
            slot.status, slot.live_url, slot.campaign_post_id = (
                "posted",
                post["live_url"],
                post["id"],
            )
            slot.updated_at = self.now()
            self.add_submission(db, slot, post["id"], post["live_url"])
            return slot_view(db, slot)

    def cancel(self, user_id, slot_id) -> dict:
        with self.database.transaction() as db:
            slot = self.owned_slot(db, user_id, slot_id)
            if slot.status != "scheduled":
                raise ApiError(
                    "INVALID_STATE", "Only a post that hasn't gone out can be canceled.", 409
                )
            batch_id = slot.publish_batch_id if slot.method == "api" else None
        if batch_id:
            self.publishing.cancel(user_id, batch_id)
        with self.database.transaction() as db:
            slot = db.get(ScheduleSlotRecord, slot_id)
            slot.status, slot.updated_at = "canceled", self.now()
            return slot_view(db, slot)

    # ----- submissions, budgets, overview, digest -----

    def update_submission(self, user_id, submission_id, body: SubmissionUpdate) -> dict:
        with self.database.transaction() as db:
            submission = db.get(SubmissionRecord, submission_id)
            if not submission or submission.user_id != user_id:
                raise ApiError("NOT_FOUND", "Submission not found.", 404)
            submission.status = body.status
            if body.status == "submitted" and submission.submitted_at is None:
                submission.submitted_at = self.now()
            if body.rejectionReason is not None:
                submission.rejection_reason = body.rejectionReason.strip() or None
            if body.payoutUsd is not None:
                submission.payout_usd = body.payoutUsd
            submission.updated_at = self.now()
            return submission_view(db, submission)

    def set_budget(self, user_id, campaign_id, body: BudgetBody) -> list[dict]:
        with self.database.transaction() as db:
            campaign = db.get(CampaignRecord, campaign_id)
            if not campaign or campaign.user_id != user_id:
                raise ApiError("NOT_FOUND", "Campaign not found.", 404)
            campaign.budget_remaining_usd = body.remainingUsd
            campaign.budget_alert_below_usd = body.alertBelowUsd
            campaign.budget_updated_at = self.now()
            return budget_alerts(db, user_id)

    def overview(self, user_id) -> dict:
        now = self.now()
        with self.database.transaction() as db:
            slots = list(
                db.scalars(
                    select(ScheduleSlotRecord)
                    .where(
                        ScheduleSlotRecord.user_id == user_id,
                        ScheduleSlotRecord.status == "scheduled",
                    )
                    .order_by(ScheduleSlotRecord.slot_at)
                )
            )
            ready = db.scalars(
                select(SubmissionRecord)
                .where(SubmissionRecord.user_id == user_id, SubmissionRecord.status == "ready")
                .order_by(SubmissionRecord.created_at)
            )
            scheduled_variants = set(
                db.scalars(
                    select(ScheduleSlotRecord.variant_id).where(
                        ScheduleSlotRecord.user_id == user_id, ScheduleSlotRecord.status.in_(ACTIVE)
                    )
                )
            )
            approved = [
                v
                for v in db.scalars(
                    select(VariantRecord.id).where(
                        VariantRecord.user_id == user_id, VariantRecord.review_status == "approved"
                    )
                )
                if v not in scheduled_variants
            ]
            return {
                "upcoming": [slot_view(db, s) for s in slots],
                "bundles_due": [
                    slot_view(db, s)
                    for s in slots
                    if s.method == "manual" and s.slot_at <= now + 86_400_000
                ],
                "ready_to_submit": [submission_view(db, s) for s in ready],
                "budget_alerts": budget_alerts(db, user_id),
                "approved_waiting": len(approved),
            }

    def digest(self, user_id) -> dict:
        view = self.overview(user_id)
        day = datetime.fromtimestamp(self.now() / 1000, UTC).date().isoformat()
        lines = [f"Clip Factory digest for {day}"]
        if view["bundles_due"]:
            lines.append(f"\nPost by hand in the next 24 h ({len(view['bundles_due'])}):")
            for s in view["bundles_due"]:
                when = datetime.fromtimestamp(s["slot_at"] / 1000, UTC).strftime("%H:%M UTC")
                lines.append(f"- {when} {s['account_label']} for {s['campaign_name']}")
        if view["ready_to_submit"]:
            lines.append(f"\nSubmit to the campaigns ({len(view['ready_to_submit'])}):")
            for s in view["ready_to_submit"]:
                lines.append(
                    f"- {s['campaign_name']}: {s['live_url']}"
                    + (f"  (submit at {s['campaign_url']})" if s["campaign_url"] else "")
                )
        if view["budget_alerts"]:
            lines.append("\nBudgets running low (prioritise these):")
            for a in view["budget_alerts"]:
                lines.append(
                    f"- {a['campaign_name']}: ${a['remaining_usd']:,.2f} left"
                    + (" (used up)" if a["used_up"] else "")
                )
        if view["approved_waiting"]:
            lines.append(
                f"\n{view['approved_waiting']} approved clip(s) are waiting to be scheduled."
            )
        if len(lines) == 1:
            lines.append("\nNothing to post or submit today.")
        return {
            "day": day,
            "text": "\n".join(lines),
            "bundles_due": view["bundles_due"],
            "ready_to_submit": view["ready_to_submit"],
            "budget_alerts": view["budget_alerts"],
        }
