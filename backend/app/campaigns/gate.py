"""The posting gate for campaign footage: one check used by every posting path.

API publishing (now or scheduled, including the auto-post queue's hand-off) and manual
posting all call `require_post` before anything goes out, and `record_post` once it
does. A failure raises COMPLIANCE_FAILED naming every broken rule.
"""

import re

from sqlalchemy import select

from ..db_models import RenderRecord
from ..errors import ApiError
from ..social.db_models import PublishJob
from ..store import oid
from . import compliance
from .db_models import (
    CampaignAccountRecord,
    CampaignPostRecord,
    CampaignRecord,
    CampaignSourceRecord,
    ClipFingerprintRecord,
)
from .fingerprint import near_duplicate
from .models import CampaignBody

RENDER_SIZES = {1080: (1080, 1920), 720: (720, 1280)}
LIVE_URL = {
    "youtube": r"https://(www\.|m\.)?(youtube\.com/(shorts/|watch\?v=)|youtu\.be/)[\w-]{6,}",
    "tiktok": r"https://(www\.|vm\.|m\.)?tiktok\.com/(@[\w.-]+/video/\d+|[\w]+/?)",
    "x": r"https://(www\.|mobile\.)?(x|twitter)\.com/\w{1,15}/status/\d+",
    "instagram": r"https://(www\.)?instagram\.com/(reel|reels|p)/[\w-]+",
}


def campaign_view(db, record: CampaignRecord) -> dict:
    sources = list(
        db.scalars(
            select(CampaignSourceRecord.project_id)
            .where(CampaignSourceRecord.campaign_id == record.id)
            .order_by(CampaignSourceRecord.added_at)
        )
    )
    accounts = [
        account_view(a)
        for a in db.scalars(
            select(CampaignAccountRecord)
            .where(CampaignAccountRecord.campaign_id == record.id)
            .order_by(CampaignAccountRecord.created_at)
        )
    ]
    return {
        **{name: getattr(record, name) for name in CampaignBody.model_fields},
        "id": record.id,
        "sources": sources,
        "accounts": accounts,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def account_view(account: CampaignAccountRecord) -> dict:
    return {
        "id": account.id,
        "platform": account.platform,
        "handle": account.handle,
        "social_account_id": account.social_account_id,
        "api": account.social_account_id is not None,
    }


def campaign_for_render(db, render: RenderRecord) -> CampaignRecord | None:
    source = db.get(CampaignSourceRecord, render.projectId)
    return db.get(CampaignRecord, source.campaign_id) if source else None


def caption_for(platform: str, metadata: dict) -> str:
    """The text a platform will show, from publish metadata."""
    tags = " ".join(metadata.get("hashtags") or [])
    if platform == "youtube":
        return f"{metadata.get('title', '')}\n{metadata.get('description', '')}\n{tags}"
    if platform == "x":
        return metadata.get("text", "")
    return f"{metadata.get('caption', '')}\n{tags}"


def similar_renders(db, user_id: str, render_id: str) -> set[str]:
    """This render and every other render of the user's that is near-identical to it."""
    mine = db.get(ClipFingerprintRecord, render_id)
    if mine is None:
        return {render_id}
    others = db.scalars(
        select(ClipFingerprintRecord).where(
            ClipFingerprintRecord.user_id == user_id,
            ClipFingerprintRecord.render_id != render_id,
        )
    )
    return {render_id} | {o.render_id for o in others if near_duplicate(mine, o)}


def active_posts(db, render_ids: set[str]) -> list[CampaignPostRecord]:
    """Posts of these renders that went out or are still going out (failed or canceled
    API jobs don't count)."""
    posts = db.scalars(
        select(CampaignPostRecord).where(CampaignPostRecord.render_id.in_(render_ids))
    )
    active = []
    for post in posts:
        if post.method == "api":
            job = db.get(PublishJob, post.publish_job_id) if post.publish_job_id else None
            if job is None or job.status == "failed":
                continue
        active.append(post)
    return active


def duplicate_rules(db, campaign: CampaignRecord, account, render: RenderRecord) -> list[dict]:
    posts = active_posts(db, similar_renders(db, render.userId, render.id))
    elsewhere = [p for p in posts if p.campaign_id != campaign.id]
    rules = []
    if elsewhere:
        other = db.get(CampaignRecord, elsewhere[0].campaign_id)
        rules.append(
            compliance.rule(
                "unique_across_campaigns",
                False,
                f'This clip (or a near-identical one) was already posted for "{other.name if other else "another campaign"}". '
                "One clip can only earn in one campaign.",
            )
        )
    else:
        rules.append(
            compliance.rule("unique_across_campaigns", True, "Not posted for any other campaign.")
        )
    if account is not None:
        here = [
            p for p in posts if p.campaign_id == campaign.id and p.campaign_account_id == account.id
        ]
        limit = campaign.repost_limit
        rules.append(
            compliance.rule(
                "repost_limit",
                len(here) < limit,
                f"Posted {len(here)} of {limit} allowed time(s) on {account.handle}."
                if len(here) < limit
                else f"This clip (or a near-identical one) is already posted {len(here)} time(s) on "
                f"{account.handle}; the brief allows {limit}.",
            )
        )
    return rules


def resolve_account(db, campaign, platform, social_account_id=None, campaign_account_id=None):
    query = select(CampaignAccountRecord).where(CampaignAccountRecord.campaign_id == campaign.id)
    if campaign_account_id:
        account = db.scalar(query.where(CampaignAccountRecord.id == campaign_account_id))
    elif social_account_id:
        account = db.scalar(
            query.where(
                CampaignAccountRecord.social_account_id == social_account_id,
                CampaignAccountRecord.platform == platform,
            )
        )
    else:
        account = None
    if account is not None and account.platform != platform:
        account = None
    return account


def post_rules(db, campaign, render, platform, caption, account) -> list[dict]:
    view = campaign_view(db, campaign)
    width, height = RENDER_SIZES.get(render.resolution, (None, None))
    clip = compliance.Clip(
        project_id=render.projectId,
        duration=render.durationSec,
        width=width,
        height=height,
        disclosure=render.disclosure,
    )
    rules = compliance.check(view, set(view["sources"]), clip, "post", platform, caption)
    rules.append(
        compliance.rule(
            "account",
            account is not None,
            f"{account.handle} posts for this campaign."
            if account is not None
            else "This account isn't mapped to the campaign. Add it under the campaign's accounts.",
        )
    )
    return rules + duplicate_rules(db, campaign, account, render)


def require_post(
    db, user_id, render_id, platform, caption, social_account_id=None, campaign_account_id=None
):
    """Raise COMPLIANCE_FAILED unless this post follows its campaign's brief.

    Returns (campaign, campaign account), or (None, None) for footage outside any campaign.
    """
    render = db.get(RenderRecord, render_id)
    if not render or render.userId != user_id:
        raise ApiError("NOT_FOUND", "Rendered Short not found.", 404)
    campaign = campaign_for_render(db, render)
    if campaign is None:
        return None, None
    account = resolve_account(db, campaign, platform, social_account_id, campaign_account_id)
    rules = post_rules(db, campaign, render, platform, caption, account)
    failed = [r["message"] for r in rules if r["status"] == "fail"]
    if failed:
        raise ApiError(
            "COMPLIANCE_FAILED",
            f'Not posted: this breaks the "{campaign.name}" brief. ' + " ".join(failed),
            422,
        )
    return campaign, account


def record_post(db, user_id, campaign, account, render_id, platform, method, now, **extra):
    post = CampaignPostRecord(
        id=oid("cpost"),
        user_id=user_id,
        campaign_id=campaign.id,
        campaign_account_id=account.id if account else None,
        platform=platform,
        render_id=render_id,
        method=method,
        created_at=now,
        **extra,
    )
    db.add(post)
    return post


def valid_live_url(platform: str, url: str) -> bool:
    return re.match(LIVE_URL[platform], url.strip()) is not None
