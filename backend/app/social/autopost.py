"""Auto-posting: Shorts the creator selects take the next free daily time slot.

Selecting Shorts (with an explicit approval) is the only creator step. The planner,
run by the publish worker, then writes each Short's platform copy soon after it is
queued (keeping copy the creator saved), and shortly before its slot hands it to the
normal publishing pipeline as a scheduled batch. Retries, quotas, the schedule itself
and the post links all come from that pipeline.
"""

import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import select

from ..db_models import AnalysisRunRecord, ProjectRecord, RenderRecord
from ..errors import ApiError
from ..store import oid
from .accounts import event, rate_limit
from .copy import owned_render
from .db_models import (
    AutopostItem,
    AutopostSettings,
    PublishBatch,
    PublishJob,
    SocialAccount,
    SocialCopy,
)
from .models import AutopostSettingsBody, SocialPublishRequest
from .publishing import MIN_SCHEDULE_LEAD

logger = logging.getLogger(__name__)

MINUTE = 60_000
QUEUE_LEAD = 20 * MINUTE  # the first slot a newly queued Short can take
PREPARE_AHEAD = 15 * MINUTE  # hand a Short to publishing this long before its slot
CLAIM = 5 * MINUTE  # a planner that dies mid-item frees it again after this
MAX_ATTEMPTS = 4
NAMES = {"youtube": "YouTube", "tiktok": "TikTok", "x": "X", "instagram": "Instagram"}
ACTIVE = ("queued", "scheduled")


def render_title(db, render):
    """The clip's hook, else the project name: what the creator recognizes."""
    for run in db.scalars(
        select(AnalysisRunRecord).where(AnalysisRunRecord.projectId == render.projectId)
    ):
        clip = next((c for c in run.clips or [] if c.get("id") == render.clipId), None)
        if clip and clip.get("hook"):
            return clip["hook"][:255]
    project = db.get(ProjectRecord, render.projectId)
    return ((project.name if project else None) or render.fileName)[:255]


def next_slots(slots, timezone, now_ms, taken, count):
    """The next `count` free slot times (epoch ms) at least QUEUE_LEAD from now."""
    zone = ZoneInfo(timezone)
    day = datetime.fromtimestamp(now_ms / 1000, zone).date()
    taken, found = set(taken), []
    for offset in range(400):
        date = day + timedelta(days=offset)
        for slot in sorted(slots):
            hour, minute = map(int, slot.split(":"))
            at = int(
                datetime(date.year, date.month, date.day, hour, minute, tzinfo=zone).timestamp()
                * 1000
            )
            if at < now_ms + QUEUE_LEAD or at in taken:
                continue
            taken.add(at)
            found.append(at)
            if len(found) == count:
                return found
    raise ApiError("AUTOPOST_FULL", "Your posting queue is full. Add more posting times.", 409)


def settings_view(record):
    if not record:
        return None
    return {
        "timezone": record.timezone,
        "slots": record.slots,
        "platforms": record.platforms,
        **record.options,
    }


class AutopostService:
    def __init__(self, database, publishing, copy, clock):
        self.database, self.publishing, self.copy, self.clock = (
            database,
            publishing,
            copy,
            clock,
        )

    def now(self):
        return int(self.clock() * 1000)

    def preview_url(self, db, render_id):
        """A 30-minute signed link to the rendered video, while it still exists."""
        from ..routers.media import media_signature

        render = db.get(RenderRecord, render_id)
        if not render or render.expiresAt <= self.now():
            return None
        expires = self.now() // 1000 + 30 * 60
        key = self.publishing.app_settings.media_signing_key
        signature = media_signature(render_id, expires, key)
        return f"/v1/rendered/{render_id}?expires={expires}&signature={signature}"

    # ---------- creator actions ----------

    def view(self, user_id):
        now = self.now()
        with self.database.transaction() as db:
            items = list(
                db.scalars(
                    select(AutopostItem)
                    .where(AutopostItem.user_id == user_id)
                    .order_by(AutopostItem.slot_at)
                    .limit(200)
                )
            )
            views = []
            for item in items:
                batch = (
                    db.get(PublishBatch, item.publish_batch_id) if item.publish_batch_id else None
                )
                views.append(
                    {
                        **{
                            key: getattr(item, key)
                            for key in (
                                "id",
                                "render_id",
                                "title",
                                "slot_at",
                                "status",
                                "copy_ready",
                                "error_code",
                                "error_message_safe",
                                "created_at",
                            )
                        },
                        "batch": self.publishing.batch_view(db, batch) if batch else None,
                        "url": self.preview_url(db, item.render_id),
                    }
                )
            busy = {item.render_id for item in items} | set(
                db.scalars(select(PublishJob.render_id).where(PublishJob.user_id == user_id))
            )
            candidates = []
            for render in db.scalars(
                select(RenderRecord)
                .where(RenderRecord.userId == user_id, RenderRecord.expiresAt > now)
                .order_by(RenderRecord.createdAt.desc())
                .limit(100)
            ):
                project = db.get(ProjectRecord, render.projectId)
                if render.id in busy or not project or project.status == "deleted":
                    continue
                candidates.append(
                    {
                        "render_id": render.id,
                        "title": render_title(db, render),
                        "project_name": project.name,
                        "resolution": render.resolution,
                        "duration_sec": render.durationSec,
                        "created_at": render.createdAt,
                        "expires_at": render.expiresAt,
                        "url": self.preview_url(db, render.id),
                    }
                )
            return {
                "settings": settings_view(db.get(AutopostSettings, user_id)),
                "items": views,
                "candidates": candidates,
            }

    def save_settings(self, user_id, body: AutopostSettingsBody):
        with self.database.transaction() as db:
            record = db.get(AutopostSettings, user_id)
            if not record:
                record = AutopostSettings(user_id=user_id)
                db.add(record)
            record.timezone, record.slots, record.platforms = (
                body.timezone,
                body.slots,
                body.platforms,
            )
            record.options = {
                "youtube": body.youtube.model_dump(),
                "tiktok": body.tiktok.model_dump() if body.tiktok else None,
                "instagram": body.instagram.model_dump(),
                "accounts": dict(body.accounts),
            }
            record.updated_at = self.now()
            event(db, user_id, "autopost_settings_saved", self.now())
        return self.view(user_id)

    def missing_accounts(self, db, user_id, platforms):
        connected = set(
            db.scalars(select(SocialAccount.platform).where(SocialAccount.user_id == user_id))
        )
        missing = [NAMES[p] for p in platforms if p not in connected]
        if missing:
            raise ApiError(
                "AUTOPOST_ACCOUNT_MISSING",
                f"Connect {' and '.join(missing)}, or turn it off in auto-posting settings.",
                409,
            )

    def enqueue(self, user_id, render_ids):
        now = self.now()
        media_dir = self.publishing.app_settings.media_dir
        with self.database.transaction() as db:
            settings = db.get(AutopostSettings, user_id)
            if not settings:
                raise ApiError(
                    "AUTOPOST_NOT_CONFIGURED", "Set your posting times before queuing Shorts.", 409
                )
            self.missing_accounts(db, user_id, settings.platforms)
            rate_limit(db, user_id, "autopost", now, 10)
            renders = []
            for render_id in render_ids:
                render, _path = owned_render(db, user_id, render_id, now, True, media_dir)
                if db.scalar(
                    select(AutopostItem.id).where(
                        AutopostItem.user_id == user_id, AutopostItem.render_id == render_id
                    )
                ):
                    raise ApiError("ALREADY_QUEUED", "A selected Short is already queued.", 409)
                if db.scalar(
                    select(PublishJob.id).where(
                        PublishJob.user_id == user_id, PublishJob.render_id == render_id
                    )
                ):
                    raise ApiError(
                        "ALREADY_PUBLISHED",
                        "A selected Short was already published or scheduled. Check its publishing history.",
                        409,
                    )
                renders.append(render)
            slots = next_slots(
                settings.slots, settings.timezone, now, self.taken(db, user_id), len(renders)
            )
            for render, slot in zip(renders, slots, strict=True):
                item = AutopostItem(
                    id=oid("apost"),
                    user_id=user_id,
                    render_id=render.id,
                    project_id=render.projectId,
                    title=render_title(db, render),
                    slot_at=slot,
                    status="queued",
                    copy_ready=False,
                    attempts=0,
                    next_attempt_at=now,
                    approved_at=now,
                    created_at=now,
                    updated_at=now,
                )
                db.add(item)
                self.publishing.keep_render(db, render.id, slot)
                event(db, user_id, "autopost_queued", now, resource=item.id)
        return self.view(user_id)

    def taken(self, db, user_id):
        """Times already used by queued Shorts and by posts scheduled by hand."""
        return set(
            db.scalars(
                select(AutopostItem.slot_at).where(
                    AutopostItem.user_id == user_id, AutopostItem.status.in_(ACTIVE)
                )
            )
        ) | set(
            db.scalars(
                select(PublishJob.scheduled_at).where(
                    PublishJob.user_id == user_id,
                    PublishJob.status == "scheduled",
                    PublishJob.scheduled_at.is_not(None),
                )
            )
        )

    def owned(self, db, user_id, item_id):
        item = db.get(AutopostItem, item_id)
        if not item or item.user_id != user_id:
            raise ApiError("NOT_FOUND", "Queued Short not found.", 404)
        return item

    def remove(self, user_id, item_id):
        """Take a Short out of the queue. Posts not yet started are canceled; a Short
        that is posting right now can't be removed."""
        with self.database.transaction() as db:
            item = self.owned(db, user_id, item_id)
            statuses = (
                set(
                    db.scalars(
                        select(PublishJob.status).where(
                            PublishJob.publish_batch_id == item.publish_batch_id
                        )
                    )
                )
                if item.publish_batch_id
                else set()
            )
            if statuses - {"scheduled", "published", "failed"}:
                raise ApiError(
                    "AUTOPOST_STARTED", "This Short is posting now. Wait for it to finish.", 409
                )
            batch_id = item.publish_batch_id if "scheduled" in statuses else None
        if batch_id:
            self.publishing.cancel(user_id, batch_id)  # raises if it started meanwhile
        with self.database.transaction() as db:
            item = db.get(AutopostItem, item_id)
            if item:
                db.delete(item)
                event(db, user_id, "autopost_removed", self.now(), resource=item_id)
        return self.view(user_id)

    def retry(self, user_id, item_id):
        now = self.now()
        with self.database.transaction() as db:
            item = self.owned(db, user_id, item_id)
            if item.status != "failed":
                raise ApiError("INVALID_STATE", "Only a failed Short can be retried.", 409)
            settings = db.get(AutopostSettings, user_id)
            if not settings:
                raise ApiError(
                    "AUTOPOST_NOT_CONFIGURED", "Set your posting times before retrying.", 409
                )
            owned_render(
                db, user_id, item.render_id, now, True, self.publishing.app_settings.media_dir
            )
            if item.slot_at < now + QUEUE_LEAD:  # its slot has passed: take the next free one
                item.slot_at = next_slots(
                    settings.slots, settings.timezone, now, self.taken(db, user_id), 1
                )[0]
                self.publishing.keep_render(db, item.render_id, item.slot_at)
            item.status, item.attempts, item.next_attempt_at = "queued", 0, now
            item.error_code = item.error_message_safe = None
            item.updated_at = now
            event(db, user_id, "autopost_retried", now, resource=item.id)
        return self.view(user_id)

    # ---------- planner (runs in the publish worker) ----------

    def run_once(self):
        """Advance one queued Short. Returns False when nothing is due."""
        now = self.now()
        with self.database.transaction() as db:
            item = db.scalar(
                select(AutopostItem)
                .where(
                    AutopostItem.status == "queued",
                    AutopostItem.next_attempt_at <= now,
                )
                .where(
                    (AutopostItem.copy_ready.is_(False))
                    | (AutopostItem.slot_at <= now + PREPARE_AHEAD)
                )
                .order_by(AutopostItem.slot_at)
                .limit(1)
            )
            if not item:
                return False
            item.attempts += 1
            item.next_attempt_at = now + CLAIM
            item.updated_at = now
            item_id, user_id, render_id, slot_at, copy_ready = (
                item.id,
                item.user_id,
                item.render_id,
                item.slot_at,
                item.copy_ready,
            )
            settings = db.get(AutopostSettings, user_id)
            platforms = list(settings.platforms) if settings else []
            options = dict(settings.options) if settings else {}
        try:
            if not settings:
                raise ApiError(
                    "AUTOPOST_NOT_CONFIGURED", "Set your posting times, then retry.", 409
                )
            if not copy_ready:
                # Selecting the Short approved its transcript for AI copy. Saved copy is kept.
                self.copy.generate(user_id, render_id, platforms, False, True)
                self.update(item_id, copy_ready=True, attempts=0, next_attempt_at=self.now())
                logger.info("autopost item=%s step=copy result=ready", item_id)
                return True
            key = f"autopost-{item_id}"
            batch = self.adopt(user_id, key) or self.publishing.start(
                user_id,
                render_id,
                self.request(user_id, render_id, platforms, options, slot_at),
                key,
            )
            self.update(
                item_id,
                status="scheduled",
                publish_batch_id=batch["id"],
                error_code=None,
                error_message_safe=None,
            )
            logger.info(
                "autopost item=%s step=schedule result=scheduled batch=%s", item_id, batch["id"]
            )
        except ValidationError:
            self.failed(
                item_id,
                ApiError(
                    "COPY_INVALID",
                    "The saved copy doesn't fit a platform's limits. Edit it in Review & publish, then retry.",
                    422,
                ),
            )
        except ApiError as error:
            self.failed(item_id, error)
        return True

    def adopt(self, user_id, key):
        """A batch an earlier, interrupted run already created for this item."""
        with self.database.transaction() as db:
            batch = db.scalar(
                select(PublishBatch).where(
                    PublishBatch.user_id == user_id, PublishBatch.idempotency_key == key
                )
            )
            return {"id": batch.id} if batch else None

    def request(self, user_id, render_id, platforms, options, slot_at):
        with self.database.transaction() as db:
            self.missing_accounts(db, user_id, platforms)
            copy = {
                r.platform: r.content
                for r in db.scalars(select(SocialCopy).where(SocialCopy.render_id == render_id))
            }
            targets = []
            for platform in platforms:
                chosen = (options.get("accounts") or {}).get(platform)
                query = select(SocialAccount).where(
                    SocialAccount.user_id == user_id, SocialAccount.platform == platform
                )
                account = (chosen and db.scalar(query.where(SocialAccount.id == chosen))) or (
                    db.scalar(query.order_by(SocialAccount.created_at))
                )
                if platform not in copy:
                    raise ApiError(
                        "COPY_MISSING",
                        f"This Short has no {NAMES[platform]} copy. Write it in Review & publish, then retry.",
                        409,
                    )
                targets.append(
                    {
                        "platform": platform,
                        "social_account_id": account.id,
                        platform: {**copy[platform], **(options.get(platform) or {})},
                    }
                )
        # A slot that is about to pass (or passed while the worker was down) posts now.
        when = (
            datetime.fromtimestamp(slot_at / 1000, UTC)
            if slot_at >= self.now() + MIN_SCHEDULE_LEAD + 5_000
            else None
        )
        return SocialPublishRequest(targets=targets, approved=True, scheduled_at=when)

    def update(self, item_id, **fields):
        with self.database.transaction() as db:
            item = db.get(AutopostItem, item_id)
            if not item:  # removed by the creator meanwhile
                return
            for key, value in fields.items():
                setattr(item, key, value)
            item.updated_at = self.now()

    def failed(self, item_id, error):
        transient = error.status == 429 or (
            error.status >= 500 and error.code != "COPY_UNAVAILABLE"
        )
        with self.database.transaction() as db:
            item = db.get(AutopostItem, item_id)
            if not item:
                return
            again = transient and item.attempts < MAX_ATTEMPTS
            item.status = "queued" if again else "failed"
            item.error_code, item.error_message_safe = error.code, error.message
            item.next_attempt_at = self.now() + min(30, 2**item.attempts) * MINUTE
            item.updated_at = self.now()
            logger.warning(
                "autopost item=%s result=%s error=%s attempt=%d",
                item_id,
                "retrying" if again else "failed",
                error.code,
                item.attempts,
            )
            if not again:
                event(db, item.user_id, "autopost_failed", self.now(), resource=item_id)
