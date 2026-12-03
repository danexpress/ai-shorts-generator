"""Clip Factory: watched folders, mined moments and their variants."""

from fastapi import APIRouter, Request

from ..factory.service import (
    FactoryFolderRequest,
    FactoryMomentView,
    FactoryOverview,
    FactoryQAResult,
    qa_results,
)
from ..social.security import SocialUser

router = APIRouter(prefix="/v1/factory", tags=["Clip Factory"])


@router.get("", response_model=FactoryOverview, operation_id="getFactory")
def overview(request: Request, user: SocialUser, campaignId: str | None = None):
    """Watched folders, imported sources, clips in each stage and today's spend."""
    return request.app.state.factory.overview(user, campaignId)


@router.post("/folders", response_model=FactoryOverview, operation_id="addWatchFolder")
def add_folder(body: FactoryFolderRequest, request: Request, user: SocialUser):
    """Watch a local folder (under WATCH_FOLDER_ROOT) or an S3/Spaces prefix for a campaign."""
    return request.app.state.factory.add_folder(user, body)


@router.delete("/folders/{id}", response_model=FactoryOverview, operation_id="removeWatchFolder")
def remove_folder(id: str, request: Request, user: SocialUser):
    return request.app.state.factory.remove_folder(user, id)


@router.post("/scan", response_model=FactoryOverview, operation_id="scanWatchFolders")
def scan(request: Request, user: SocialUser):
    """Scan the watched folders now instead of waiting for the next pass."""
    return request.app.state.factory.scan(user)


@router.get(
    "/projects/{id}/moments", response_model=list[FactoryMomentView], operation_id="listMoments"
)
def moments(id: str, request: Request, user: SocialUser):
    """Mined moments of a source, best first, with scores, reasons and variants."""
    return request.app.state.factory.moments(user, id)


@router.post(
    "/moments/{id}/approve", response_model=list[FactoryMomentView], operation_id="approveMoment"
)
def approve(id: str, request: Request, user: SocialUser):
    """Approve a moment for rendering: its variants are planned and queued."""
    return request.app.state.factory.approve_moment(user, id)


@router.get("/variants/{id}/qa", response_model=list[FactoryQAResult], operation_id="listVariantQA")
def variant_qa(id: str, request: Request, user: SocialUser):
    """Every automatic QA check run on a variant's renders, with its reason."""
    return qa_results(request.app.state.factory, user, id)
