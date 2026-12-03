"""Authenticated render creation for selected suggestions."""

import re
import uuid

from fastapi import APIRouter, Request
from sqlalchemy import select

from ..auth import StoreDep, UserDep
from ..campaigns.db_models import ClipFingerprintRecord
from ..campaigns.fingerprint import frame_hashes
from ..campaigns.service import require_render_compliance
from ..captions.formats import with_disclosure
from ..captions.presets import FONTS_DIR, PRESETS
from ..captions.service import render_captions, track_view
from ..db_models import RenderRecord, UploadRecord
from ..errors import ApiError
from ..models import RenderedClip, RenderRequest
from ..renderer import RendererUnavailable, RenderFailed, ffmpeg_path, render_short
from ..social.copy import render_context
from .media import media_signature

router = APIRouter(prefix="/v1/projects", tags=["Renders"])


@router.post("/{id}/render", response_model=RenderedClip, operation_id="renderClip")
def render_project_clip(
    id: str, body: RenderRequest, request: Request, store: StoreDep, user: UserDep
):
    project = store.owned(user, id)
    if project.status != "ready" or project.clipsStale or not project.currentRunId:
        raise ApiError("INVALID_STATE", "Project suggestions must be ready before rendering.", 409)
    upload = store.db.scalar(select(UploadRecord).where(UploadRecord.projectId == id))
    if not upload or not upload.storedName or project.sourceExpired:
        raise ApiError("NOT_FOUND", "The source video is no longer available to render.", 404)
    source_root = (store.settings.media_dir / "sources").resolve()
    source = (source_root / upload.storedName).resolve()
    if source.parent != source_root or not source.is_file():
        raise ApiError("NOT_FOUND", "The source video is no longer available to render.", 404)
    clips = store.run(project.currentRunId)["clips"]
    clip = next((item for item in clips if item["id"] == body.clipId), None)
    if not clip:
        raise ApiError("INVALID_INPUT", "Choose a clip from the current suggestions.", 422)
    if body.captionPreset is not None and body.captionPreset not in PRESETS:
        raise ApiError("INVALID_INPUT", "Choose one of the available caption styles.", 422)
    # Captions come from the saved/derived track, never from a new transcription.
    captions = (
        render_captions(track_view(store, project, clip), body.captionPreset)
        if (body.captions)
        else None
    )
    # Campaign footage must follow its brief; refuse a render that would break it.
    campaign = require_render_compliance(
        request.app.state.campaigns, store.db, project, clip, body.burnDisclosure
    )
    disclosure = None
    ass = captions[0] if captions else None
    if campaign and body.burnDisclosure:
        end = round(min(campaign.disclosure_seconds, clip["duration"]), 3)
        disclosure = {"text": campaign.disclosure_text, "start": 0.0, "end": end}
        ass = with_disclosure(ass, campaign.disclosure_text, end, body.captionPreset)

    render_id = "rnd_" + uuid.uuid4().hex
    render_root = (store.settings.media_dir / "renders").resolve()
    render_root.mkdir(parents=True, exist_ok=True)
    stored_name = render_id + ".mp4"
    temporary = render_root / (render_id + ".tmp.mp4")
    destination = render_root / stored_name
    try:
        render_short(
            source,
            temporary,
            clip["start"],
            clip["duration"],
            body.resolution,
            store.settings.ffmpeg_binary,
            framing=body.framing,
            captions_ass=ass,
            fonts_dir=FONTS_DIR,
        )
        temporary.replace(destination)
    except RendererUnavailable as exc:
        temporary.unlink(missing_ok=True)
        raise ApiError(
            "RENDERER_UNAVAILABLE",
            str(exc) or "Video rendering is not available on this server.",
            503,
        )
    except RenderFailed:
        temporary.unlink(missing_ok=True)
        raise ApiError("RENDER_FAILED", "The video could not be rendered. Try again.", 422)

    now = store.now()
    base = re.sub(r"[^a-zA-Z0-9_-]+", "-", project.name).strip("-").lower() or "short"
    hook = re.sub(r"[^a-zA-Z0-9_-]+", "-", clip["hook"]).strip("-").lower()[:48].strip("-")
    filename = f"{base}-{hook or 'short'}-{body.resolution}p.mp4"
    expires_at = now + store.settings.render_retention_days * 86_400_000
    record = RenderRecord(
        id=render_id,
        projectId=id,
        userId=user.id,
        clipId=body.clipId,
        storedName=stored_name,
        fileName=filename,
        resolution=body.resolution,
        durationSec=clip["duration"],
        sizeBytes=destination.stat().st_size,
        createdAt=now,
        expiresAt=expires_at,
        framing=body.framing,
        captions=captions[1] if captions else None,
        disclosure=disclosure,
    )
    store.db.add(record)
    # Fingerprint every render (source range + per-second perceptual hashes), so a clip
    # can't be posted to two campaigns or reposted beyond a brief's limit.
    store.db.add(
        ClipFingerprintRecord(
            render_id=render_id,
            user_id=user.id,
            project_id=id,
            source_start=clip["start"],
            source_end=clip["end"],
            hashes=frame_hashes(destination, ffmpeg_path(store.settings.ffmpeg_binary)),
            created_at=now,
        )
    )
    store.db.flush()
    try:
        render_context(store.db, record)
    except ApiError:
        pass  # Missing copy context never prevents rendering/downloading.
    project.renderCount += 1
    expires = now // 1000 + 30 * 60
    signature = media_signature(render_id, expires, store.settings.media_signing_key)
    base_url = f"/v1/rendered/{render_id}?expires={expires}&signature={signature}"
    return {
        "id": render_id,
        "projectId": id,
        "clipId": body.clipId,
        "filename": filename,
        "resolution": body.resolution,
        "durationSec": clip["duration"],
        "bytes": destination.stat().st_size,
        "createdAt": now,
        "expiresAt": expires_at,
        "url": base_url,
        "downloadUrl": base_url + "&download=true",
        "framing": body.framing,
        "captions": captions is not None,
        "captionPreset": captions[1]["preset"] if captions else None,
        "disclosure": disclosure,
    }
