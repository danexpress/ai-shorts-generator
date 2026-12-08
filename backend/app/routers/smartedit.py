"""Smart Edit: word-timed, versioned edit decision lists for a clip."""

from fastapi import APIRouter, Request

from ..smartedit.service import (
    EditVersionView,
    EdlCheck,
    EdlCheckResult,
    EdlSave,
    SmartEditRequest,
    SmartEditView,
)
from ..social.security import SocialUser

router = APIRouter(tags=["Smart Edit"])


@router.post(
    "/v1/projects/{project_id}/clips/{clip_id}/smart-edits",
    response_model=SmartEditView,
    operation_id="createSmartEdit",
)
def create(
    project_id: str, clip_id: str, body: SmartEditRequest, request: Request, user: SocialUser
):
    """Start a Smart Edit of a clip: words are aligned and a first jump-cut EDL drafted."""
    return request.app.state.smartedit.create(user, project_id, clip_id, body)


@router.get("/v1/smart-edits/{id}", response_model=SmartEditView, operation_id="getSmartEdit")
def get(id: str, request: Request, user: SocialUser):
    return request.app.state.smartedit.get(user, id)


@router.put("/v1/smart-edits/{id}/edl", response_model=SmartEditView, operation_id="saveSmartEdit")
def save(id: str, body: EdlSave, request: Request, user: SocialUser):
    """Save an edited EDL as a new version (validated; small problems are fixed)."""
    return request.app.state.smartedit.save(user, id, body)


@router.post(
    "/v1/smart-edits/{id}/check", response_model=EdlCheckResult, operation_id="checkSmartEdit"
)
def check(id: str, body: EdlCheck, request: Request, user: SocialUser):
    """Validate an EDL without saving it."""
    return request.app.state.smartedit.check(user, id, body)


@router.get(
    "/v1/smart-edits/{id}/versions",
    response_model=list[EditVersionView],
    operation_id="listSmartEditVersions",
)
def versions(id: str, request: Request, user: SocialUser):
    return request.app.state.smartedit.versions(user, id)


@router.post(
    "/v1/smart-edits/{id}/versions/{version}/restore",
    response_model=SmartEditView,
    operation_id="restoreSmartEditVersion",
)
def restore(id: str, version: int, request: Request, user: SocialUser):
    return request.app.state.smartedit.restore(user, id, version)


@router.post(
    "/v1/smart-edits/{id}/retry", response_model=SmartEditView, operation_id="retrySmartEdit"
)
def retry(id: str, request: Request, user: SocialUser):
    return request.app.state.smartedit.retry(user, id)
