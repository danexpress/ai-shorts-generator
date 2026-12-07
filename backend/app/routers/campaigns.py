"""Clipper Mode: campaigns, their footage, brief extraction and compliance checks."""

from fastapi import APIRouter, Request

from ..campaigns.models import (
    CampaignAccountRequest,
    CampaignBody,
    CampaignBriefDraft,
    CampaignBriefRequest,
    CampaignCheckRequest,
    CampaignCheckResult,
    CampaignExport,
    CampaignExportRequest,
    CampaignPostRequest,
    CampaignPostView,
    CampaignSourceRequest,
    CampaignView,
)
from ..models import Ok
from ..social.security import SocialUser

router = APIRouter(prefix="/v1", tags=["Campaigns"])


@router.get("/campaigns", response_model=list[CampaignView], operation_id="listCampaigns")
def list_campaigns(request: Request, user: SocialUser):
    return request.app.state.campaigns.list(user)


@router.post("/campaigns", response_model=CampaignView, operation_id="createCampaign")
def create_campaign(body: CampaignBody, request: Request, user: SocialUser):
    """Save a campaign the creator confirmed (for example after reviewing a brief draft)."""
    return request.app.state.campaigns.save(user, body)


@router.post(
    "/campaign-briefs", response_model=CampaignBriefDraft, operation_id="extractCampaignBrief"
)
def extract_brief(body: CampaignBriefRequest, request: Request, user: SocialUser):
    """Read a pasted brief into a draft. Nothing is saved: the creator reviews the draft
    and saves it with createCampaign. Uses one monthly AI action."""
    return request.app.state.campaigns.extract(user, body.brief)


@router.get("/campaigns/{id}", response_model=CampaignView, operation_id="getCampaign")
def get_campaign(id: str, request: Request, user: SocialUser):
    return request.app.state.campaigns.get(user, id)


@router.put("/campaigns/{id}", response_model=CampaignView, operation_id="updateCampaign")
def update_campaign(id: str, body: CampaignBody, request: Request, user: SocialUser):
    return request.app.state.campaigns.save(user, body, id)


@router.delete("/campaigns/{id}", response_model=Ok, operation_id="deleteCampaign")
def delete_campaign(id: str, request: Request, user: SocialUser):
    request.app.state.campaigns.delete(user, id)
    return {"ok": True}


@router.post(
    "/campaigns/{id}/sources", response_model=CampaignView, operation_id="addCampaignSource"
)
def add_source(id: str, body: CampaignSourceRequest, request: Request, user: SocialUser):
    """Mark an uploaded video as this campaign's footage (one campaign per video)."""
    return request.app.state.campaigns.add_source(user, id, body.projectId)


@router.delete(
    "/campaigns/{id}/sources/{projectId}",
    response_model=CampaignView,
    operation_id="removeCampaignSource",
)
def remove_source(id: str, projectId: str, request: Request, user: SocialUser):
    return request.app.state.campaigns.remove_source(user, id, projectId)


@router.post(
    "/campaigns/{id}/check", response_model=CampaignCheckResult, operation_id="checkCampaignClip"
)
def check_clip(id: str, body: CampaignCheckRequest, request: Request, user: SocialUser):
    """Check a suggested clip (before render) or a render with its platform and caption
    (before posting) against the campaign's brief, rule by rule."""
    return request.app.state.campaigns.check(user, id, body)


@router.post(
    "/campaigns/{id}/accounts", response_model=CampaignView, operation_id="addCampaignAccount"
)
def add_account(id: str, body: CampaignAccountRequest, request: Request, user: SocialUser):
    """Map an account to the campaign: a connected account, or a handle you post from."""
    return request.app.state.campaigns.add_account(user, id, body)


@router.delete(
    "/campaigns/{id}/accounts/{accountId}",
    response_model=CampaignView,
    operation_id="removeCampaignAccount",
)
def remove_account(id: str, accountId: str, request: Request, user: SocialUser):
    return request.app.state.campaigns.remove_account(user, id, accountId)


@router.post(
    "/campaigns/{id}/manual-export",
    response_model=CampaignExport,
    operation_id="exportCampaignClip",
)
def export_clip(id: str, body: CampaignExportRequest, request: Request, user: SocialUser):
    """The MP4 and a caption with every element the brief requires, for posting by hand."""
    return request.app.state.campaigns.export(user, id, body)


@router.get(
    "/campaigns/{id}/posts", response_model=list[CampaignPostView], operation_id="listCampaignPosts"
)
def list_posts(id: str, request: Request, user: SocialUser):
    return request.app.state.campaigns.posts(user, id)


@router.post(
    "/campaigns/{id}/posts", response_model=CampaignPostView, operation_id="recordCampaignPost"
)
def record_post(id: str, body: CampaignPostRequest, request: Request, user: SocialUser):
    """Log a manual post by its live URL. It passes the same brief, duplicate and repost
    checks as API posting, and is refused if any rule fails."""
    return request.app.state.campaigns.record_manual_post(user, id, body)
