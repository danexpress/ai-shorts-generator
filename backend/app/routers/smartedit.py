"""Smart Edit: word-timed, versioned edit decision lists for a clip."""

from fastapi import APIRouter, Request

from ..smartedit.service import (
    EditVersionView,
    EdlCheck,
    EdlCheckResult,
    EdlSave,
    SmartEditRedraftRequest,
    SmartEditRenderRequest,
    SmartEditRequest,
    SmartEditView,
)
from ..social.security import SocialUser
from .media import stream_file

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


@router.get(
    "/v1/projects/{project_id}/clips/{clip_id}/smart-edits",
    response_model=list[SmartEditView],
    operation_id="listSmartEdits",
)
def for_clip(project_id: str, clip_id: str, request: Request, user: SocialUser):
    """This clip's Smart Edits, newest first."""
    return request.app.state.smartedit.for_clip(user, project_id, clip_id)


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


@router.post(
    "/v1/smart-edits/{id}/redraft", response_model=SmartEditView, operation_id="redraftSmartEdit"
)
def redraft(id: str, body: SmartEditRedraftRequest, request: Request, user: SocialUser):
    """Draft a new version with other settings (an AI draft uses one AI action)."""
    return request.app.state.smartedit.redraft(user, id, body)


@router.post(
    "/v1/smart-edits/{id}/render", response_model=SmartEditView, operation_id="renderSmartEdit"
)
def render(id: str, body: SmartEditRenderRequest, request: Request, user: SocialUser):
    """Render the current version: a 480p preview, or the final 1080x1920 render."""
    return request.app.state.smartedit.render(user, id, body)


@router.get("/v1/smart-edit-previews/{id}", operation_id="streamSmartEditPreview")
def stream_preview(id: str, request: Request, expires: int, signature: str):
    path = request.app.state.smartedit.preview_file(id, expires, signature)
    return stream_file(request, path, "video/mp4")
