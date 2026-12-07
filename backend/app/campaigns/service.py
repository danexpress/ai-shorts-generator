"""Campaign records, their sources, brief extraction and compliance checks."""

import logging
import time

from sqlalchemy import select

from ..ai_usage import charge_action, record_tokens
from ..db_models import AnalysisRunRecord, ProjectRecord, RenderRecord
from ..errors import ApiError
from ..llm import LLMUnavailable
from ..llm_openai import build_llm
from ..social.accounts import rate_limit
from ..store import oid
from . import compliance, gate
from .db_models import (
    CampaignAccountRecord,
    CampaignPostRecord,
    CampaignRecord,
    CampaignSourceRecord,
)
from .extract import ExtractionFailed, extract
from .models import CampaignBody

logger = logging.getLogger(__name__)
EXTRACT_PER_MINUTE = 6


class CampaignPosting:
    """Campaign accounts, the manual-post path and the posts list (mixed into the service)."""

    def add_account(self, user_id, campaign_id, body):
        from ..social.db_models import SocialAccount

        with self.database.transaction() as db:
            campaign = self.owned(db, user_id, campaign_id)
            social_account_id, handle = None, (body.handle or "").strip()
            if body.socialAccountId:
                account = db.get(SocialAccount, body.socialAccountId)
                if not account or account.user_id != user_id or account.platform != body.platform:
                    raise ApiError("NOT_FOUND", "Connected account not found.", 404)
                social_account_id = account.id
                handle = account.label or account.username or account.account_name
            exists = db.scalar(
                select(CampaignAccountRecord.id).where(
                    CampaignAccountRecord.campaign_id == campaign.id,
                    CampaignAccountRecord.platform == body.platform,
                    CampaignAccountRecord.handle == handle,
                )
            )
            if exists:
                raise ApiError("ALREADY_ADDED", "This account already posts for the campaign.", 409)
            db.add(
                CampaignAccountRecord(
                    id=oid("cacct"),
                    campaign_id=campaign.id,
                    user_id=user_id,
                    platform=body.platform,
                    social_account_id=social_account_id,
                    handle=handle[:200],
                    created_at=self.now(),
                )
            )
            campaign.updated_at = self.now()
            db.flush()
            return self.view(db, campaign)

    def remove_account(self, user_id, campaign_id, account_id):
        with self.database.transaction() as db:
            campaign = self.owned(db, user_id, campaign_id)
            account = db.get(CampaignAccountRecord, account_id)
            if not account or account.campaign_id != campaign.id:
                raise ApiError("NOT_FOUND", "Campaign account not found.", 404)
            db.delete(account)
            campaign.updated_at = self.now()
            db.flush()
            return self.view(db, campaign)

    def campaign_account(self, db, campaign, account_id):
        account = db.get(CampaignAccountRecord, account_id)
        if not account or account.campaign_id != campaign.id:
            raise ApiError("NOT_FOUND", "Campaign account not found.", 404)
        return account

    def export(self, user_id, campaign_id, body):
        """The MP4 link and a ready caption for posting by hand, with its check."""
        from ..routers.media import media_signature
        from ..social.db_models import SocialCopy

        with self.database.transaction() as db:
            campaign = self.owned(db, user_id, campaign_id)
            account = self.campaign_account(db, campaign, body.campaignAccountId)
            render = db.get(RenderRecord, body.renderId)
            if not render or render.userId != user_id:
                raise ApiError("NOT_FOUND", "Rendered Short not found.", 404)
            if render.expiresAt <= self.now():
                raise ApiError("ASSET_EXPIRED", "This render has expired. Render it again.", 410)
            saved = db.get(SocialCopy, (render.id, account.platform))
            caption = compose_caption(
                gate.campaign_view(db, campaign), account.platform, saved.content if saved else None
            )
            rules = gate.post_rules(db, campaign, render, account.platform, caption, account)
            expires = self.now() // 1000 + 30 * 60
            signature = media_signature(render.id, expires, self.settings.media_signing_key)
            return {
                "filename": render.fileName,
                "downloadUrl": f"/v1/rendered/{render.id}?expires={expires}&signature={signature}&download=true",
                "caption": caption,
                "check": {
                    "ok": all(r["status"] != "fail" for r in rules),
                    "campaignId": campaign.id,
                    "stage": "post",
                    "rules": rules,
                },
            }

    def record_manual_post(self, user_id, campaign_id, body):
        """Log a clip the creator posted by hand, after the same gate API posts pass."""
        with self.database.transaction() as db:
            campaign = self.owned(db, user_id, campaign_id)
            account = self.campaign_account(db, campaign, body.campaignAccountId)
            if not gate.valid_live_url(account.platform, body.liveUrl):
                raise ApiError(
                    "INVALID_LIVE_URL",
                    f"Paste the post's public {compliance.PLATFORM_NAMES[account.platform]} link.",
                    422,
                )
            url = body.liveUrl.strip()
            if db.scalar(
                select(CampaignPostRecord.id).where(
                    CampaignPostRecord.user_id == user_id, CampaignPostRecord.live_url == url
                )
            ):
                raise ApiError("ALREADY_LOGGED", "This post is already logged.", 409)
            render = db.get(RenderRecord, body.renderId)
            footage_of = gate.campaign_for_render(db, render) if render else None
            if render and (footage_of is None or footage_of.id != campaign.id):
                raise ApiError(
                    "COMPLIANCE_FAILED", "This render isn't cut from this campaign's footage.", 422
                )
            gate.require_post(
                db,
                user_id,
                body.renderId,
                account.platform,
                body.caption,
                campaign_account_id=account.id,
            )
            post = gate.record_post(
                db,
                user_id,
                campaign,
                account,
                body.renderId,
                account.platform,
                "manual",
                self.now(),
                live_url=url,
                caption=body.caption,
            )
            db.flush()
            return post_view(db, post)

    def posts(self, user_id, campaign_id):
        with self.database.transaction() as db:
            campaign = self.owned(db, user_id, campaign_id)
            return [
                post_view(db, p)
                for p in db.scalars(
                    select(CampaignPostRecord)
                    .where(CampaignPostRecord.campaign_id == campaign.id)
                    .order_by(CampaignPostRecord.created_at.desc())
                )
            ]


def post_view(db, post) -> dict:
    from ..social.db_models import PublishJob

    account = (
        db.get(CampaignAccountRecord, post.campaign_account_id)
        if post.campaign_account_id
        else None
    )
    if post.method == "api":
        job = db.get(PublishJob, post.publish_job_id) if post.publish_job_id else None
        status = job.status if job else "canceled"
        live = post.live_url or (job.platform_post_url if job else None)
    else:
        status, live = "posted", post.live_url
    return {
        "id": post.id,
        "campaign_id": post.campaign_id,
        "campaign_account_id": post.campaign_account_id,
        "handle": account.handle if account else None,
        "platform": post.platform,
        "render_id": post.render_id,
        "method": post.method,
        "status": status,
        "live_url": live,
        "created_at": post.created_at,
    }


def compose_caption(campaign: dict, platform: str, copy: dict | None) -> str:
    """The saved platform copy plus every required element it lacks (disclosure first)."""
    caption = gate.caption_for(platform, copy).strip() if copy else ""
    additions = []
    for field, kind in (
        ("required_text", "text"),
        ("required_mentions", "mention"),
        ("required_links", "link"),
        ("required_hashtags", "hashtag"),
    ):
        for needle in campaign.get(field) or []:
            if not compliance.caption_has(caption + " " + " ".join(additions), needle, kind):
                additions.append(needle)
    if additions:
        caption = (caption + "\n" + " ".join(additions)).strip()
    text = campaign.get("disclosure_text") or ""
    if (
        campaign.get("disclosure_placement") in ("caption", "both")
        and text.lower() not in caption.lower()
    ):
        caption = (text + " " + caption).strip()
    return caption


class CampaignService(CampaignPosting):
    def __init__(self, database, settings, clock=time.time, model_factory=None):
        self.database, self.settings, self.clock = database, settings, clock
        self.model_factory = model_factory or (
            lambda: build_llm(
                settings,
                settings.campaign_model,
                "medium",
                "default",
                purpose="Campaign brief",
                max_tokens=8000,
            )
        )

    def now(self) -> int:
        return int(self.clock() * 1000)

    # ---------- records ----------

    def view(self, db, record: CampaignRecord) -> dict:
        return gate.campaign_view(db, record)

    def owned(self, db, user_id: str, campaign_id: str) -> CampaignRecord:
        record = db.get(CampaignRecord, campaign_id)
        if not record or record.user_id != user_id:
            raise ApiError("NOT_FOUND", "Campaign not found.", 404)
        return record

    def list(self, user_id: str) -> list[dict]:
        with self.database.transaction() as db:
            records = db.scalars(
                select(CampaignRecord)
                .where(CampaignRecord.user_id == user_id)
                .order_by(CampaignRecord.updated_at.desc())
            )
            return [self.view(db, r) for r in records]

    def get(self, user_id: str, campaign_id: str) -> dict:
        with self.database.transaction() as db:
            return self.view(db, self.owned(db, user_id, campaign_id))

    def save(self, user_id: str, body: CampaignBody, campaign_id: str | None = None) -> dict:
        """Create or replace a campaign with values the creator confirmed."""
        now = self.now()
        with self.database.transaction() as db:
            if campaign_id:
                record = self.owned(db, user_id, campaign_id)
            else:
                record = CampaignRecord(id=oid("cmp"), user_id=user_id, created_at=now)
                db.add(record)
            for name, value in body.model_dump().items():
                setattr(record, name, value)
            record.updated_at = now
            db.flush()
            return self.view(db, record)

    def delete(self, user_id: str, campaign_id: str) -> None:
        with self.database.transaction() as db:
            record = self.owned(db, user_id, campaign_id)
            for source in db.scalars(
                select(CampaignSourceRecord).where(CampaignSourceRecord.campaign_id == record.id)
            ):
                db.delete(source)
            db.delete(record)

    # ---------- sources ----------

    def add_source(self, user_id: str, campaign_id: str, project_id: str) -> dict:
        with self.database.transaction() as db:
            record = self.owned(db, user_id, campaign_id)
            project = db.get(ProjectRecord, project_id)
            if not project or project.userId != user_id or project.status == "deleted":
                raise ApiError("NOT_FOUND", "Project not found.", 404)
            if project.sourceType != "upload":
                raise ApiError(
                    "SOURCE_NOT_LOCAL",
                    "Campaign footage must be a video file you uploaded.",
                    422,
                )
            existing = db.get(CampaignSourceRecord, project_id)
            if existing and existing.campaign_id != record.id:
                other = db.get(CampaignRecord, existing.campaign_id)
                raise ApiError(
                    "SOURCE_IN_OTHER_CAMPAIGN",
                    f'This video is already footage for "{other.name if other else "another campaign"}". '
                    "Each source belongs to one campaign.",
                    409,
                )
            if not existing:
                db.add(
                    CampaignSourceRecord(
                        project_id=project_id,
                        campaign_id=record.id,
                        user_id=user_id,
                        added_at=self.now(),
                    )
                )
                record.updated_at = self.now()
            db.flush()
            return self.view(db, record)

    def remove_source(self, user_id: str, campaign_id: str, project_id: str) -> dict:
        with self.database.transaction() as db:
            record = self.owned(db, user_id, campaign_id)
            source = db.get(CampaignSourceRecord, project_id)
            if not source or source.campaign_id != record.id:
                raise ApiError("NOT_FOUND", "That video isn't a source of this campaign.", 404)
            db.delete(source)
            record.updated_at = self.now()
            db.flush()
            return self.view(db, record)

    # ---------- brief extraction ----------

    def extract(self, user_id: str, brief: str) -> dict:
        """A draft for the creator to confirm. Nothing is saved."""
        with self.database.transaction() as db:
            rate_limit(db, user_id, "brief_extraction", self.now(), EXTRACT_PER_MINUTE)
            charge_action(db, self.settings, user_id, "brief_extraction", self.now())
        if self.settings.campaign_model == "demo":
            raise ApiError(
                "EXTRACTION_UNAVAILABLE",
                "Brief extraction needs CAMPAIGN_MODEL set to a Claude or openai: model.",
                503,
            )
        llm = self.model_factory()
        try:
            return extract(llm, brief)
        except LLMUnavailable as exc:
            raise ApiError("EXTRACTION_UNAVAILABLE", str(exc), 503) from None
        except ExtractionFailed:
            raise ApiError(
                "EXTRACTION_FAILED", "The brief couldn't be read. Fill in the fields yourself.", 502
            ) from None
        finally:
            try:
                with self.database.transaction() as db:
                    record_tokens(
                        db, user_id, "brief_extraction", getattr(llm, "usage", None), self.now()
                    )
            except Exception:  # accounting never fails the request
                logger.exception("Could not record AI token usage for user %s", user_id)

    # ---------- compliance ----------

    def campaign_for_project(self, db, project_id: str) -> CampaignRecord | None:
        source = db.get(CampaignSourceRecord, project_id)
        return db.get(CampaignRecord, source.campaign_id) if source else None

    def suggested_clip(self, db, project: ProjectRecord, clip_id: str) -> dict:
        run = db.get(AnalysisRunRecord, project.currentRunId) if project.currentRunId else None
        clip = next((c for c in (run.clips if run else []) if c.get("id") == clip_id), None)
        if not clip:
            raise ApiError("NOT_FOUND", "Clip not found in the current suggestions.", 404)
        return clip

    def rules(self, db, campaign: CampaignRecord, clip, stage, platform=None, caption=None):
        view = self.view(db, campaign)
        return compliance.check(view, set(view["sources"]), clip, stage, platform, caption)

    def check(self, user_id: str, campaign_id: str, body) -> dict:
        with self.database.transaction() as db:
            campaign = self.owned(db, user_id, campaign_id)
            if body.renderId:
                render = db.get(RenderRecord, body.renderId)
                if not render or render.userId != user_id:
                    raise ApiError("NOT_FOUND", "Rendered Short not found.", 404)
                account = gate.resolve_account(
                    db, campaign, body.platform, body.socialAccountId, body.campaignAccountId
                )
                rules = gate.post_rules(db, campaign, render, body.platform, body.caption, account)
                return {
                    "ok": all(r["status"] != "fail" for r in rules),
                    "campaignId": campaign.id,
                    "stage": "post",
                    "rules": rules,
                }
            else:
                project = db.get(ProjectRecord, body.projectId)
                if not project or project.userId != user_id or project.status == "deleted":
                    raise ApiError("NOT_FOUND", "Project not found.", 404)
                found = self.suggested_clip(db, project, body.clipId)
                clip = compliance.Clip(
                    project_id=project.id,
                    duration=found["end"] - found["start"],
                    burn_disclosure=body.burnDisclosure,
                )
                stage = "render"
            rules = self.rules(db, campaign, clip, stage, body.platform, body.caption)
            return {
                "ok": all(r["status"] != "fail" for r in rules),
                "campaignId": campaign.id,
                "stage": stage,
                "rules": rules,
            }


def require_render_compliance(service, db, project, clip, burn_disclosure) -> CampaignRecord | None:
    """Block a render that would break its campaign's brief. Returns the campaign."""
    campaign = service.campaign_for_project(db, project.id)
    if campaign is None:
        if burn_disclosure:
            raise ApiError(
                "NO_CAMPAIGN", "Only a campaign's footage has a disclosure to burn in.", 422
            )
        return None
    if burn_disclosure and not campaign.disclosure_text:
        raise ApiError("INVALID_INPUT", "This campaign has no disclosure text to burn in.", 422)
    rules = service.rules(
        db,
        campaign,
        compliance.Clip(
            project_id=project.id,
            duration=clip["end"] - clip["start"],
            burn_disclosure=burn_disclosure,
        ),
        "render",
    )
    failed = [r["message"] for r in rules if r["status"] == "fail"]
    if failed:
        raise ApiError(
            "COMPLIANCE_FAILED",
            f'This clip breaks the "{campaign.name}" brief: ' + " ".join(failed),
            422,
        )
    return campaign
