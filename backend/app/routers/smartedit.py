"""Smart Edit: word-timed, versioned edit decision lists for a clip."""

import tempfile
from pathlib import Path

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel

from ..errors import ApiError
from ..smartedit.assets import MAX_BYTES
from ..smartedit.service import (
    EditVersionView,
    EdlCheck,
    EdlCheckResult,
    EdlSave,
    SmartEditAssetView,
    SmartEditRedraftRequest,
    SmartEditRenderRequest,
    SmartEditRequest,
    SmartEditView,
)
from ..smartedit.styles import SubtitleStyle, styles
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


@router.get(
    "/v1/smart-edit-subtitle-styles",
    response_model=list[SubtitleStyle],
    operation_id="listSubtitleStyles",
)
def subtitle_styles(user: SocialUser):
    """Smart Edit subtitle styles (built in, plus any JSON files in SUBTITLE_PRESETS_DIR)."""
    return [style.public() for style in styles().values()]


class SmartEditMusicTrack(BaseModel):
    id: str
    label: str


@router.get(
    "/v1/smart-edit-music",
    response_model=list[SmartEditMusicTrack],
    operation_id="listSmartEditMusic",
)
def music_tracks(request: Request, user: SocialUser):
    """Tracks in the music library (STORY_MUSIC_DIR) a Smart Edit can put under the voice."""
    from ..story import music

    return music.available(request.app.state.settings)


# ---------- assets ----------


@router.get(
    "/v1/smart-edit-assets",
    response_model=list[SmartEditAssetView],
    operation_id="listSmartEditAssets",
)
def list_assets(request: Request, user: SocialUser, campaignId: str | None = None):
    """The creator's B-roll and product assets, with licence and credits (newest first)."""
    return request.app.state.smartedit.assets(user, campaignId)


@router.delete("/v1/smart-edit-assets/{id}", status_code=204, operation_id="deleteSmartEditAsset")
def delete_asset(id: str, request: Request, user: SocialUser):
    request.app.state.smartedit.delete_asset(user, id)


@router.get("/v1/smart-edit-assets/{id}/thumb", operation_id="streamSmartEditAssetThumb")
def asset_thumb(id: str, request: Request, expires: int, signature: str):
    path = request.app.state.smartedit.thumb_file(id, expires, signature)
    return stream_file(request, path, "image/jpeg")


@router.post(
    "/v1/campaigns/{campaign_id}/assets",
    response_model=SmartEditAssetView,
    operation_id="uploadCampaignAsset",
)
async def upload_campaign_asset(
    campaign_id: str,
    request: Request,
    user: SocialUser,
    label: str | None = Query(default=None, max_length=200),
):
    """Upload a campaign's own asset (raw body: a JPEG, PNG or WebP image, or an MP4, MOV
    or WebM video, at most 200 MB). Smart Edit prefers these over stock and AI images."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    with tempfile.TemporaryDirectory(prefix="asset-") as folder:
        path = Path(folder) / "upload"
        size = 0
        with path.open("wb") as handle:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ApiError("INVALID_INPUT", "Assets can be at most 200 MB.", 413)
                handle.write(chunk)
        if size == 0:
            raise ApiError("INVALID_INPUT", "The upload was empty.", 422)
        return request.app.state.smartedit.add_campaign_asset(
            user, campaign_id, path, content_type, label
        )
