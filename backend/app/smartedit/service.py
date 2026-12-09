"""Smart Edit API service, and the runner that prepares and renders edits.

Creating a Smart Edit queues it. The processing worker's runner then:
1. aligns the clip's words (WhisperX) and labels speakers;
2. tracks faces for 9:16 reframing;
3. finds cut candidates and drafts an EDL: by an LLM (hook, keep, emphasis; one AI
   action) or by rules (jump cuts only), then plans shots (reframing, punch-ins,
   speaker switching, split screen) and validates it.
Every change is a new, validated version; nothing is overwritten. Rendering compiles a
version into one FFmpeg pass: a 480p preview to review, or a 1080x1920 final render
that becomes a normal render (fingerprinted, checked against the campaign brief).
"""

import hashlib
import hmac
import json
import logging
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import or_, select

from ..ai_usage import charge_action, record_tokens
from ..campaigns.db_models import CampaignRecord, CampaignSourceRecord
from ..campaigns.service import CampaignService, require_render_compliance
from ..db_models import ProjectRecord, RenderRecord, TranscriptRecord, UploadRecord
from ..errors import ApiError
from ..factory.costs import record_cost
from ..factory.guard import budget_open
from ..llm import LLMUnavailable
from ..renderer import RendererUnavailable, RenderFailed, ffmpeg_path
from ..rendering import record_render
from ..social.models import SocialInput
from ..store import Store
from ..story import music
from .assets import asset_dir, context_assets, delete_asset, file_of
from .assets import public as asset_public
from .assets import signature as asset_signature
from .assets import store as asset_store
from .broll import Chooser, PlanFailed, overlay_for, plan
from .compile import QUALITIES
from .cutfinder import find_cuts
from .db_models import EditAssetRecord, EditRecord, EditVersionRecord
from .draft import lighter, rules_edl
from .edl import EDL, Context, CutMap, EditRules, validate
from .faces import build_detector, track
from .factory import variant_ready
from .llm_draft import draft_with_escalation
from .render import render_edl, render_key
from .shots import PACING, emphasis_guess, plan_shots
from .styles import styles as subtitle_styles
from .timing import TimingFailed, build_aligner, build_embedder, clip_timing

logger = logging.getLogger(__name__)
LEASE_MS = 15 * 60_000
MAX_ATTEMPTS = 3
PREVIEW_LINK_SECONDS = 1800

Aggressiveness = Literal["off", "light", "medium", "high"]
Platform = Literal["any", "shorts", "tiktok", "reels"]


class SmartEditRequest(SocialInput):
    aggressiveness: Aggressiveness = "medium"
    platform: Platform = "any"
    # ai: an LLM picks the hook, what to keep and emphasis words (one AI action).
    draft: Literal["ai", "rules"] = "ai"
    splitScreen: bool = True
    shotSeconds: float | None = Field(default=None, ge=1.0, le=10.0)
    # With an AI draft: also plan B-roll and product visuals (part of the same action).
    broll: bool = True


class SmartEditRedraftRequest(SocialInput):
    aggressiveness: Aggressiveness | None = None
    platform: Platform | None = None
    draft: Literal["ai", "rules"] | None = None
    splitScreen: bool | None = None
    shotSeconds: float | None = Field(default=None, ge=1.0, le=10.0)
    broll: bool | None = None


class EdlSave(SocialInput):
    edl: dict
    baseVersion: int = Field(ge=0)


class EdlCheck(SocialInput):
    edl: dict


class SmartEditRenderRequest(SocialInput):
    quality: Literal["preview", "final"] = "preview"


class EdlCheckResult(BaseModel):
    ok: bool
    fixes: list[str]
    errors: list[str]
    edl: dict | None


class EditVersionView(BaseModel):
    version: int
    author: str
    model: str | None
    fixes: list[str]
    createdAt: int


class SmartEditRenderView(BaseModel):
    status: Literal["queued", "rendering", "done", "failed"] | None
    quality: str | None
    version: int | None
    error: str | None
    seconds: float | None  # time the last render took (not counting cache hits)
    costUsd: float | None
    cached: bool  # the last render reused an identical earlier one
    checks: list[dict]  # quality checks of the latest final render
    renderId: str | None
    previewVersion: int | None
    previewUrl: str | None


class SmartEditAssetView(BaseModel):
    id: str
    campaignId: str | None
    source: str  # campaign | pexels | pixabay | flux | hf | card
    kind: str  # campaign | stock | ai | graphic
    media: str  # image | video
    width: int | None
    height: int | None
    duration: float | None
    label: str | None
    query: str | None
    pageUrl: str | None
    author: str | None
    authorUrl: str | None
    licence: str
    licenceUrl: str | None
    attribution: str | None
    thumbUrl: str | None
    createdAt: int


class SmartEditView(BaseModel):
    id: str
    projectId: str
    clipId: str
    clipStart: float
    clipEnd: float
    status: Literal["queued", "timing", "ready", "failed"]
    error: str | None
    aggressiveness: str
    platform: str
    draft: str
    splitScreen: bool
    shotSeconds: float
    timing: dict | None
    people: int
    words: list[dict]
    cuts: list[dict]
    version: int
    edl: dict | None
    fixes: list[str]
    broll: bool
    moments: list[dict]  # B-roll moments: what was searched, scored and chosen or skipped
    assets: list[SmartEditAssetView]  # assets the current version's overlays use
    render: SmartEditRenderView
    createdAt: int
    updatedAt: int


def edl_hash(edl: dict) -> str:
    return hashlib.sha256(json.dumps(edl, sort_keys=True).encode()).hexdigest()


def preview_signature(edit_id: str, expires: int, key: str) -> str:
    message = f"smart-edit-preview:{edit_id}:{expires}".encode()
    return hmac.new(key.encode(), message, hashlib.sha256).hexdigest()


def preview_dir(settings) -> Path:
    return (settings.media_dir / "smartedit-previews").resolve()


def rules_for(campaign: CampaignRecord | None) -> EditRules:
    if campaign is None:
        return EditRules()
    return EditRules(
        allow_broll=campaign.allow_broll is not False,
        allow_stock=campaign.allow_stock is not False,
        allow_ai_images=campaign.allow_ai_images is not False,
        allow_edits=campaign.allow_edits is not False,
        allow_music=campaign.allow_music is not False,
    )


def campaign_of(db, project_id: str) -> CampaignRecord | None:
    source = db.get(CampaignSourceRecord, project_id)
    return db.get(CampaignRecord, source.campaign_id) if source else None


def context_for(db, settings, edit: EditRecord) -> Context:
    project = db.get(ProjectRecord, edit.project_id)
    campaign = campaign_of(db, edit.project_id)
    speakers = (edit.timing or {}).get("speakers") or None
    return Context(
        source_duration=float(project.durationSec or edit.clip_end),
        words=edit.words or [],
        rules=rules_for(campaign),
        min_seconds=campaign.min_seconds if campaign else None,
        max_seconds=campaign.max_seconds if campaign else None,
        presets=set(subtitle_styles()),
        music_tracks={t["id"] for t in music.available(settings)},
        speakers=set(speakers) if speakers else None,
        assets=context_assets(db, edit.user_id),
        campaign_id=campaign.id if campaign else None,
    )


def save_version(db, edit: EditRecord, edl: EDL, author, fixes, now, model=None, cost=0.0):
    data = edl.model_dump(mode="json")
    edit.version += 1
    db.add(
        EditVersionRecord(
            id="edv_" + uuid.uuid4().hex[:24],
            edit_id=edit.id,
            version=edit.version,
            author=author,
            edl=data,
            edl_hash=edl_hash(data),
            fixes=fixes,
            model=model,
            cost_usd=cost,
            created_at=now,
        )
    )
    edit.updated_at = now


def version_record(db, edit: EditRecord, version: int | None = None):
    number = edit.version if version is None else version
    if not number:
        return None
    return db.scalar(
        select(EditVersionRecord).where(
            EditVersionRecord.edit_id == edit.id, EditVersionRecord.version == number
        )
    )


def shot_seconds(edit: EditRecord) -> float:
    return edit.shot_seconds or PACING.get(edit.platform, 2.5)


def used_assets(db, settings, edl: dict | None, now_s) -> list[dict]:
    ids = {o["asset_id"] for o in (edl or {}).get("overlays", [])}
    if not ids or settings is None:
        return []
    rows = db.scalars(select(EditAssetRecord).where(EditAssetRecord.id.in_(ids)))
    return [asset_public(settings, a, now_s or 0) for a in rows]


def view(db, edit: EditRecord, settings=None, now_s: float | None = None) -> dict:
    current = version_record(db, edit)
    preview_url = None
    if settings is not None and edit.preview_name and now_s is not None:
        expires = int(now_s) + PREVIEW_LINK_SECONDS
        signature = preview_signature(edit.id, expires, settings.media_signing_key)
        preview_url = f"/v1/smart-edit-previews/{edit.id}?expires={expires}&signature={signature}"
    return {
        "id": edit.id,
        "projectId": edit.project_id,
        "clipId": edit.clip_id,
        "clipStart": edit.clip_start,
        "clipEnd": edit.clip_end,
        "status": edit.status,
        "error": edit.error,
        "aggressiveness": edit.aggressiveness,
        "platform": edit.platform,
        "draft": edit.draft_mode or "rules",
        "splitScreen": edit.split_screen is not False,
        "shotSeconds": shot_seconds(edit),
        "timing": edit.timing,
        "people": len((edit.faces or {}).get("people") or []),
        "words": edit.words or [],
        "cuts": edit.cuts or [],
        "version": edit.version,
        "edl": current.edl if current else None,
        "fixes": current.fixes if current else [],
        "broll": edit.broll is not False,
        "moments": edit.moments or [],
        "assets": used_assets(db, settings, current.edl if current else None, now_s),
        "render": {
            "status": edit.render_status,
            "quality": edit.render_quality,
            "version": edit.render_version,
            "error": edit.render_error,
            "seconds": edit.render_seconds,
            "costUsd": edit.render_cost_usd,
            "cached": bool(edit.render_cached),
            "checks": edit.render_checks or [],
            "renderId": edit.render_id,
            "previewVersion": edit.preview_version,
            "previewUrl": preview_url,
        },
        "createdAt": edit.created_at,
        "updatedAt": edit.updated_at,
    }


@dataclass
class RenderJob:
    """Everything one render of an EDL version needs, gathered in one transaction."""

    edl: EDL
    words: list
    source: Path
    quality: object
    duration: float
    disclosure: dict | None
    files: dict
    sizes: dict
    faces: dict | None
    hook: dict | None
    key: str
    edit_id: str
    user_id: str
    clip_id: str

    def render(self, settings, destination: Path):
        return render_edl(
            settings, self.edl, self.words, self.source, destination, self.quality,
            self.disclosure, self.files, self.faces, self.sizes, self.hook,
        )  # fmt: skip

    def record(
        self, db, settings, project, render_id, destination, snapshot, version, now, suffix=None
    ):
        """Save the final render: a normal render, fingerprinted with every stretch used."""
        record_render(
            db,
            settings,
            render_id=render_id,
            project=project,
            user_id=self.user_id,
            clip={
                "id": self.clip_id,
                "start": min(s.start for s in self.edl.segments),
                "end": max(s.end for s in self.edl.segments),
                "duration": self.duration,
                "hook": (self.hook or {}).get("text") or "",
            },
            destination=destination,
            resolution=1080,
            framing="smart",
            captions=snapshot,
            disclosure=self.disclosure,
            now=now,
            filename_suffix=suffix or f"-smart-v{version}",
            source_ranges=[[s.start, s.end] for s in self.edl.segments],
            edit_id=self.edit_id,
            edit_version=version,
        )


def render_inputs(db, settings, campaigns, edit: EditRecord, version: int, quality) -> RenderJob:
    """Validate the version against today's brief and gather its files (raises ApiError)."""
    project = db.get(ProjectRecord, edit.project_id)
    if project is None or project.status == "deleted":
        raise ApiError("NOT_FOUND", "The source project was deleted.", 404)
    record = version_record(db, edit, version)
    if record is None:
        raise ApiError("NOT_FOUND", f"Version {version} doesn't exist.", 404)
    result = validate(EDL.model_validate(record.edl), context_for(db, settings, edit))
    if not result.ok:
        raise ApiError("INVALID_EDIT", " ".join(result.errors)[:2000], 422)
    edl = result.edl
    duration = CutMap(edl.segments).duration
    upload = db.scalar(select(UploadRecord).where(UploadRecord.projectId == project.id))
    root = (settings.media_dir / "sources").resolve()
    source = (root / upload.storedName).resolve() if upload and upload.storedName else None
    if source is None or source.parent != root or not source.is_file():
        raise ApiError("ASSET_EXPIRED", "The source video is no longer available.", 410)
    campaign = campaign_of(db, project.id)
    burn = bool(campaign) and campaign.disclosure_placement in ("on_screen", "both")
    if quality.name == "final":
        clip = {"id": edit.clip_id, "start": 0.0, "end": duration}
        require_render_compliance(campaigns, db, project, clip, burn)
    disclosure = None
    if burn and campaign.disclosure_text:
        end = round(min(campaign.disclosure_seconds, duration), 3)
        disclosure = {"text": campaign.disclosure_text, "start": 0.0, "end": end}
    files, sizes, hashes = {}, {}, {}
    for asset in db.scalars(
        select(EditAssetRecord).where(EditAssetRecord.id.in_([o.asset_id for o in edl.overlays]))
    ):
        path = file_of(settings, asset)
        if path is None:
            raise ApiError("ASSET_EXPIRED", f"B-roll file for {asset.id} is missing.", 410)
        files[asset.id] = (str(path), asset.media)
        sizes[asset.id] = (asset.width or 16, asset.height or 9)
        hashes[asset.id] = asset.sha256
    hook = None
    if edit.hook_text:
        hook = {"text": edit.hook_text, "end": round(min(4.0, duration), 3)}
    transcript = db.get(TranscriptRecord, project.id)
    words = edit.words or []
    extra = {
        "source": (transcript.sourceDigest if transcript else None) or str(source),
        "disclosure": disclosure,
        "hook": hook,
        "faces": edl_hash(edit.faces or {}),
    }
    return RenderJob(
        edl=edl,
        words=words,
        source=source,
        quality=quality,
        duration=duration,
        disclosure=disclosure,
        files=files,
        sizes=sizes,
        faces=edit.faces,
        hook=hook,
        key=render_key(edl, words, quality, hashes, extra),
        edit_id=edit.id,
        user_id=edit.user_id,
        clip_id=edit.clip_id,
    )


class SmartEditService:
    def __init__(self, database, settings, clock=time.time):
        self.database, self.settings, self.clock = database, settings, clock

    def now(self) -> int:
        return int(self.clock() * 1000)

    def view(self, db, edit) -> dict:
        return view(db, edit, self.settings, self.clock())

    def owned(self, db, user_id: str, edit_id: str) -> EditRecord:
        edit = db.get(EditRecord, edit_id)
        if edit is None or edit.user_id != user_id:
            raise ApiError("NOT_FOUND", "Smart Edit not found.", 404)
        project = db.get(ProjectRecord, edit.project_id)
        if project is None or project.status == "deleted":
            raise ApiError("NOT_FOUND", "Smart Edit not found.", 404)
        return edit

    def create(self, user_id: str, project_id: str, clip_id: str, body: SmartEditRequest):
        now = self.now()
        with self.database.transaction() as db:
            store = Store(db, self.settings, self.clock)
            project = db.scalar(
                select(ProjectRecord).where(
                    ProjectRecord.id == project_id,
                    ProjectRecord.userId == user_id,
                    ProjectRecord.status != "deleted",
                )
            )
            if project is None:
                raise ApiError("NOT_FOUND", "Project not found.", 404)
            if not project.currentRunId:
                raise ApiError("INVALID_STATE", "Project suggestions must be ready first.", 409)
            clip = next(
                (c for c in store.run(project.currentRunId)["clips"] if c["id"] == clip_id), None
            )
            if clip is None:
                raise ApiError("NOT_FOUND", "Choose a clip from the current suggestions.", 404)
            if body.draft == "ai":
                charge_action(db, self.settings, user_id, "smart_edit_draft", now)
            edit = EditRecord(
                id="sme_" + uuid.uuid4().hex[:24],
                user_id=user_id,
                project_id=project.id,
                clip_id=clip_id,
                clip_start=clip["start"],
                clip_end=clip["end"],
                aggressiveness=body.aggressiveness,
                platform=body.platform,
                draft_mode=body.draft,
                split_screen=body.splitScreen,
                shot_seconds=body.shotSeconds,
                broll=body.broll,
                status="queued",
                version=0,
                attempts=0,
                created_at=now,
                updated_at=now,
            )
            db.add(edit)
            db.flush()
            return self.view(db, edit)

    def for_clip(self, user_id: str, project_id: str, clip_id: str) -> list[dict]:
        """This clip's Smart Edits, newest first (at most 10)."""
        with self.database.transaction() as db:
            edits = db.scalars(
                select(EditRecord)
                .where(
                    EditRecord.user_id == user_id,
                    EditRecord.project_id == project_id,
                    EditRecord.clip_id == clip_id,
                )
                .order_by(EditRecord.created_at.desc())
                .limit(10)
            )
            return [self.view(db, e) for e in edits]

    def get(self, user_id: str, edit_id: str) -> dict:
        with self.database.transaction() as db:
            return self.view(db, self.owned(db, user_id, edit_id))

    def redraft(self, user_id: str, edit_id: str, body: SmartEditRedraftRequest) -> dict:
        """Draft a new version with other settings (word timing and faces are cached)."""
        now = self.now()
        with self.database.transaction() as db:
            edit = self.owned(db, user_id, edit_id)
            if edit.status not in ("ready", "failed"):
                raise ApiError("INVALID_STATE", "This Smart Edit is still being prepared.", 409)
            if edit.render_status in ("queued", "rendering"):
                raise ApiError("INVALID_STATE", "Wait for the render to finish first.", 409)
            mode = body.draft or edit.draft_mode or "rules"
            if mode == "ai":
                charge_action(db, self.settings, user_id, "smart_edit_draft", now)
            edit.draft_mode = mode
            if body.aggressiveness:
                edit.aggressiveness = body.aggressiveness
            if body.platform:
                edit.platform = body.platform
            if body.splitScreen is not None:
                edit.split_screen = body.splitScreen
            if body.shotSeconds is not None:
                edit.shot_seconds = body.shotSeconds
            if body.broll is not None:
                edit.broll = body.broll
            edit.status, edit.error, edit.attempts, edit.updated_at = "queued", None, 0, now
            return self.view(db, edit)

    def check(self, user_id: str, edit_id: str, body: EdlCheck) -> dict:
        with self.database.transaction() as db:
            edit = self.owned(db, user_id, edit_id)
            result = self.validated(db, edit, body.edl)
            return {
                "ok": result.ok,
                "fixes": result.fixes,
                "errors": result.errors,
                "edl": result.edl.model_dump(mode="json") if result.edl else None,
            }

    def validated(self, db, edit: EditRecord, data: dict):
        if edit.status != "ready":
            raise ApiError("INVALID_STATE", "This Smart Edit is still being prepared.", 409)
        try:
            edl = EDL.model_validate(data)
        except ValueError as exc:
            errors = getattr(exc, "errors", list)()
            messages = [
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in errors[:10]
            ] or ["The edit is not a valid EDL."]
            raise ApiError("INVALID_INPUT", " ".join(messages)[:1000], 422) from exc
        if edl.source.project_id != edit.project_id:
            raise ApiError("INVALID_INPUT", "The EDL belongs to a different source video.", 422)
        return validate(edl, context_for(db, self.settings, edit))

    def save(self, user_id: str, edit_id: str, body: EdlSave) -> dict:
        with self.database.transaction() as db:
            edit = self.owned(db, user_id, edit_id)
            if body.baseVersion != edit.version:
                raise ApiError(
                    "EDIT_CONFLICT",
                    f"This edit changed (now version {edit.version}); reload it and try again.",
                    409,
                )
            result = self.validated(db, edit, body.edl)
            if not result.ok:
                raise ApiError("INVALID_EDIT", " ".join(result.errors)[:2000], 422)
            save_version(db, edit, result.edl, "user", result.fixes, self.now())
            return self.view(db, edit)

    def versions(self, user_id: str, edit_id: str) -> list[dict]:
        with self.database.transaction() as db:
            edit = self.owned(db, user_id, edit_id)
            return [
                {
                    "version": v.version,
                    "author": v.author,
                    "model": v.model,
                    "fixes": v.fixes,
                    "createdAt": v.created_at,
                }
                for v in db.scalars(
                    select(EditVersionRecord)
                    .where(EditVersionRecord.edit_id == edit.id)
                    .order_by(EditVersionRecord.version.desc())
                )
            ]

    def restore(self, user_id: str, edit_id: str, version: int) -> dict:
        """Make an earlier version current again (as a new version, re-validated)."""
        with self.database.transaction() as db:
            edit = self.owned(db, user_id, edit_id)
            old = version_record(db, edit, version)
            if old is None:
                raise ApiError("NOT_FOUND", f"Version {version} doesn't exist.", 404)
            result = self.validated(db, edit, old.edl)
            if not result.ok:
                raise ApiError("INVALID_EDIT", " ".join(result.errors)[:2000], 422)
            save_version(db, edit, result.edl, "user", result.fixes, self.now())
            return self.view(db, edit)

    def retry(self, user_id: str, edit_id: str) -> dict:
        with self.database.transaction() as db:
            edit = self.owned(db, user_id, edit_id)
            if edit.status != "failed":
                raise ApiError("INVALID_STATE", "Only a failed Smart Edit can be retried.", 409)
            edit.status, edit.error, edit.attempts = "queued", None, 0
            edit.updated_at = self.now()
            return self.view(db, edit)

    def render(self, user_id: str, edit_id: str, body: SmartEditRenderRequest) -> dict:
        with self.database.transaction() as db:
            edit = self.owned(db, user_id, edit_id)
            if edit.status != "ready" or not edit.version:
                raise ApiError(
                    "INVALID_STATE", "This Smart Edit has no version to render yet.", 409
                )
            if edit.render_status in ("queued", "rendering"):
                raise ApiError("INVALID_STATE", "A render of this edit is already running.", 409)
            # Check the brief now, so a final render that would break it fails right away.
            result = validate(
                EDL.model_validate(version_record(db, edit).edl),
                context_for(db, self.settings, edit),
            )
            if not result.ok:
                raise ApiError("INVALID_EDIT", " ".join(result.errors)[:2000], 422)
            edit.render_status, edit.render_quality = "queued", body.quality
            edit.render_version, edit.render_error = edit.version, None
            edit.updated_at = self.now()
            return self.view(db, edit)

    # ---------- assets ----------

    def assets(self, user_id: str, campaign_id: str | None = None) -> list[dict]:
        """The creator's asset library (optionally one campaign's uploads), newest first."""
        with self.database.transaction() as db:
            query = select(EditAssetRecord).where(EditAssetRecord.user_id == user_id)
            if campaign_id:
                self.owned_campaign(db, user_id, campaign_id)
                query = query.where(EditAssetRecord.campaign_id == campaign_id)
            rows = db.scalars(query.order_by(EditAssetRecord.created_at.desc()).limit(500))
            return [asset_public(self.settings, a, self.clock()) for a in rows]

    def owned_campaign(self, db, user_id: str, campaign_id: str) -> CampaignRecord:
        campaign = db.get(CampaignRecord, campaign_id)
        if campaign is None or campaign.user_id != user_id:
            raise ApiError("NOT_FOUND", "Campaign not found.", 404)
        return campaign

    def add_campaign_asset(
        self, user_id: str, campaign_id: str, path: Path, content_type: str, label: str | None
    ) -> dict:
        """Keep a file the campaign supplied (logo, product shot, screen recording)."""
        with self.database.transaction() as db:
            campaign = self.owned_campaign(db, user_id, campaign_id)
            record = asset_store(
                db,
                self.settings,
                user_id=user_id,
                path=path,
                content_type=content_type,
                source="campaign",
                kind="campaign",
                licence=f"Supplied by the {campaign.name} campaign for its clips",
                now=self.now(),
                ffmpeg=ffmpeg_path(self.settings.ffmpeg_binary),
                campaign_id=campaign_id,
                label=(label or "").strip()[:200] or None,
            )
            return asset_public(self.settings, record, self.clock())

    def delete_asset(self, user_id: str, asset_id: str) -> None:
        with self.database.transaction() as db:
            record = db.get(EditAssetRecord, asset_id)
            if record is None or record.user_id != user_id:
                raise ApiError("NOT_FOUND", "Asset not found.", 404)
            delete_asset(db, self.settings, record)

    def thumb_file(self, asset_id: str, expires: int, signature: str) -> Path:
        now = int(self.clock())
        expected = asset_signature(asset_id, expires, self.settings.media_signing_key)
        if expires <= now or not hmac.compare_digest(signature, expected):
            raise ApiError("UNAUTHENTICATED", "This link is invalid or expired.", 401)
        with self.database.transaction() as db:
            record = db.get(EditAssetRecord, asset_id)
            if record is None or not record.thumb_name:
                raise ApiError("NOT_FOUND", "Thumbnail not found.", 404)
            root = asset_dir(self.settings)
            path = (root / record.thumb_name).resolve()
        if path.parent != root or not path.is_file():
            raise ApiError("NOT_FOUND", "Thumbnail not found.", 404)
        return path

    def preview_file(self, edit_id: str, expires: int, signature: str) -> Path:
        now = int(self.clock())
        expected = preview_signature(edit_id, expires, self.settings.media_signing_key)
        if expires <= now or not hmac.compare_digest(signature, expected):
            raise ApiError("UNAUTHENTICATED", "This preview link is invalid or expired.", 401)
        with self.database.transaction() as db:
            edit = db.get(EditRecord, edit_id)
            project = db.get(ProjectRecord, edit.project_id) if edit else None
            if (
                edit is None
                or project is None
                or project.status == "deleted"
                or not edit.preview_name
            ):
                raise ApiError("NOT_FOUND", "Preview not found.", 404)
            root = preview_dir(self.settings)
            path = (root / edit.preview_name).resolve()
        if path.parent != root or not path.is_file():
            raise ApiError("NOT_FOUND", "Preview not found.", 404)
        return path


class SmartEditRunner:
    """Prepares queued edits and renders queued versions (run by the processing worker)."""

    def __init__(
        self,
        database,
        settings,
        clock=time.time,
        aligner=None,
        embedder=None,
        detector=None,
        models=None,
        vision=None,
        broll_sources=None,
    ):
        self.database, self.settings, self.clock = database, settings, clock
        self.owner = "smr_" + uuid.uuid4().hex[:20]
        # None: build lazily from settings; False: don't use one.
        self._aligner, self._embedder, self._detector = aligner, embedder, detector
        self._models = models  # callable -> [cheap model, escalation model]
        self._vision = vision  # vision model for the relevance check (False: none)
        self.broll_sources = broll_sources or {}  # tests: stock=[...], ai=..., http=...
        self.campaigns = CampaignService(database, settings, clock)

    def now(self) -> int:
        return int(self.clock() * 1000)

    def lazy(self, name, build):
        value = getattr(self, name)
        if value is None:
            value = build(self.settings) or False
            setattr(self, name, value)
        return value or None

    def models(self):
        if self._models is not None:
            return self._models()
        from ..llm_openai import build_llm

        if self.settings.smartedit_model == "demo":
            return []
        return [
            build_llm(
                self.settings, self.settings.smartedit_model, "low", "default", "Smart Edit", 8000
            ),
            build_llm(
                self.settings,
                self.settings.smartedit_escalation_model,
                "medium",
                "default",
                "Smart Edit escalation",
                8000,
            ),
        ]

    def vision(self):
        if self._vision is None:
            model = self.settings.smartedit_vision_model
            if model == "demo" or model.startswith("openai:"):
                self._vision = False  # the relevance check sends images to Claude
            else:
                from ..llm_openai import build_llm

                self._vision = build_llm(
                    self.settings, model, "low", "default", "B-roll check", 2000
                )
        return self._vision or None

    def add_broll(self, edit_id, edl, words, user_id, campaign_id, rules, sponsored):
        """Plan and choose B-roll for `edl`. Returns (edl, moments, image cost, models, notes)."""
        cut_map = CutMap(edl.segments)
        heard = cut_map.words(words)
        planners = self.models()[:1]
        if not planners or not heard:
            return edl, [], 0.0, [], ["B-roll wasn't planned: no AI model is configured."]
        chooser = Chooser(
            self.database,
            self.settings,
            user_id=user_id,
            campaign_id=campaign_id,
            rules=rules,
            sponsored=sponsored,
            now=self.now(),
            ffmpeg=ffmpeg_path(self.settings.ffmpeg_binary),
            vision=self.vision(),
            **self.broll_sources,
        )
        used = planners + ([chooser.vision] if chooser.vision else [])
        try:
            moments = plan(
                planners[0],
                heard,
                cut_map.duration,
                self.settings.smartedit_max_overlays,
                chooser.labels(),
            )
        except (PlanFailed, LLMUnavailable) as exc:
            return edl, [], 0.0, used, [f"B-roll wasn't planned: {str(exc)[:300]}"]
        for moment in moments:
            try:
                chooser.choose(moment)
            except Exception as exc:  # noqa: BLE001 - one moment never sinks the edit
                logger.warning("B-roll for %s failed: %s", edit_id, exc)
                moment["asset_id"], moment["skipped"] = None, "Finding an asset failed."
        chosen = [m for m in moments if m.get("asset_id")]
        notes = []
        if not chosen:
            notes.append("No B-roll was added: no source had a fitting, usable asset.")
            return edl, moments, chooser.cost, used, notes
        with self.database.transaction() as db:
            media = {
                a.id: a.media
                for a in db.scalars(
                    select(EditAssetRecord).where(
                        EditAssetRecord.id.in_([m["asset_id"] for m in chosen])
                    )
                )
            }
            ctx = context_for(db, self.settings, db.get(EditRecord, edit_id))
        with_broll = edl.model_copy(deep=True)
        with_broll.overlays = [
            overlay_for(m, number, media.get(m["asset_id"], "image"))
            for number, m in enumerate(chosen, 1)
        ]
        result = validate(with_broll, ctx)
        if not result.ok:
            notes.append("B-roll was left out: " + " ".join(result.errors)[:300])
            return edl, moments, chooser.cost, used, notes
        return result.edl, moments, chooser.cost, used, notes + result.fixes

    def claim(self) -> tuple[str, str] | None:
        now = self.now()
        with self.database.transaction() as db:
            expired = or_(EditRecord.lease_until.is_(None), EditRecord.lease_until <= now)
            edit = db.scalar(
                select(EditRecord)
                .where(
                    or_(
                        EditRecord.status == "queued",
                        (EditRecord.status == "timing") & expired,
                        EditRecord.render_status == "queued",
                        (EditRecord.render_status == "rendering") & expired,
                    )
                )
                .order_by(EditRecord.updated_at)
                .limit(1)
            )
            if edit is None:
                return None
            kind = "prepare" if edit.status in ("queued", "timing") else "render"
            if kind == "prepare":
                edit.status = "timing"
            else:
                edit.render_status = "rendering"
            edit.attempts += 1
            edit.lease_owner, edit.lease_until = self.owner, now + LEASE_MS
            return edit.id, kind

    def run_once(self) -> bool:
        claimed = self.claim()
        if claimed is None:
            return False
        edit_id, kind = claimed
        try:
            if kind == "prepare":
                self.prepare(edit_id)
            else:
                self.render_one(edit_id)
        except Exception as exc:
            logger.exception("Smart Edit %s failed (%s)", edit_id, kind)
            known = isinstance(exc, TimingFailed | ApiError | RenderFailed | RendererUnavailable)
            message = (exc.message if isinstance(exc, ApiError) else str(exc)) if known else None
            self.fail(edit_id, kind, message)
        return True

    def run(self, limit: int | None = None) -> int:
        done = 0
        while (limit is None or done < limit) and self.run_once():
            done += 1
        return done

    def fail(self, edit_id: str, kind: str, message: str | None) -> None:
        with self.database.transaction() as db:
            edit = db.get(EditRecord, edit_id)
            if edit is None or edit.lease_owner != self.owner:
                return
            retry = message is None and edit.attempts < MAX_ATTEMPTS
            text = message or "Smart Edit could not finish this step."
            if kind == "prepare":
                edit.status = "queued" if retry else "failed"
                edit.error = None if retry else text
                if not retry:
                    variant_ready(db, edit, False, text, self.now())
            else:
                edit.render_status = "queued" if retry else "failed"
                edit.render_error = None if retry else text
            edit.lease_owner = edit.lease_until = None
            edit.updated_at = self.now()

    def source_of(self, db, project) -> Path | None:
        upload = db.scalar(select(UploadRecord).where(UploadRecord.projectId == project.id))
        root = (self.settings.media_dir / "sources").resolve()
        source = (root / upload.storedName).resolve() if upload and upload.storedName else None
        if source is None or source.parent != root or not source.is_file():
            return None
        return source

    # ---------- preparing ----------

    def prepare(self, edit_id: str) -> None:
        demo = self.settings.processing_mode == "demo"
        with self.database.transaction() as db:
            edit = db.get(EditRecord, edit_id)
            project = db.get(ProjectRecord, edit.project_id)
            transcript = db.get(TranscriptRecord, edit.project_id)
            if transcript is None:
                raise ApiError("INVALID_STATE", "The transcript is no longer available.", 409)
            source = self.source_of(db, project)
            if source is None and not demo:
                raise ApiError("ASSET_EXPIRED", "The source video is no longer available.", 410)
            args = {
                "source": source,
                "source_digest": transcript.sourceDigest,
                "revision": transcript.revision,
                "segments": transcript.segments,
                "language": transcript.language or "en",
                "start": edit.clip_start,
                "end": edit.clip_end,
            }
            meta = {
                "project_id": project.id,
                "duration": float(project.durationSec or edit.clip_end),
                "width": project.width or None,
                "height": project.height or None,
                "fps": project.fps or None,
            }
            mode, user_id = edit.draft_mode or "rules", edit.user_id
        real = not demo and source is not None
        ffmpeg = ffmpeg_path(self.settings.ffmpeg_binary)
        timing = clip_timing(
            self.settings,
            ffmpeg=ffmpeg,
            aligner=self.lazy("_aligner", build_aligner) if real else None,
            embedder=self.lazy("_embedder", build_embedder) if real else None,
            audio=real,
            **args,
        )
        faces = None
        detector = self.lazy("_detector", build_detector) if real else None
        if detector is not None and meta["width"] and meta["height"]:
            try:
                faces = track(
                    self.settings,
                    source=source,
                    source_digest=args["source_digest"],
                    start=edit.clip_start,
                    end=edit.clip_end,
                    width=meta["width"],
                    height=meta["height"],
                    ffmpeg=ffmpeg,
                    detector=detector,
                )
            except Exception as exc:  # noqa: BLE001 - framing falls back to the centre
                logger.warning("Face tracking failed for %s: %s", edit_id, exc)
        with self.database.transaction() as db:
            edit = db.get(EditRecord, edit_id)
            if edit is None or edit.lease_owner != self.owner:
                return
            edit.words, edit.timing, edit.faces = timing.words, timing.public(), faces
            cuts = [
                c.public()
                for c in find_cuts(
                    timing.words, edit.clip_start, edit.clip_end, edit.aggressiveness
                )
            ]
            edit.cuts = cuts
            ctx = context_for(db, self.settings, edit)
            base = {"source": dict(meta), "platform": edit.platform}
            aggressiveness, platform = edit.aggressiveness, edit.platform
            pacing = shot_seconds(edit)
            split = edit.split_screen is not False
            want_broll = edit.broll is not False
            campaign_id = ctx.campaign_id
            style, variant_id = edit.subtitle_style, edit.variant_id
            if (
                variant_id
                and mode == "ai"
                and budget_open(db, self.settings, user_id, self.now(), "ai")
            ):
                mode = "rules"  # the factory's daily AI budget is spent: no AI draft today
                over_budget = True
            else:
                over_budget = False
        result, author, model_used, fixes, models = None, "rules", None, [], []
        if over_budget:
            fixes.append("Today's AI budget is used up, so this variant got jump cuts only.")
        if not ctx.rules.allow_edits:
            aggressiveness = "off"
            fixes.append("The brief bans edits, so the clip is kept whole (no cuts or zooms).")
        if mode == "ai":
            models = self.models()
            result, model_used, used = draft_with_escalation(
                models, timing.words, cuts, ctx, base, aggressiveness
            )
            models = used
            if result is None:
                fixes.append(
                    f"The AI draft wasn't usable ({model_used[:300]}); used the rule-based draft."
                )
                model_used = None
            else:
                author = "ai"
        level = aggressiveness
        while result is None and level is not None:
            draft = rules_edl(
                **meta,
                start=edit.clip_start,
                end=edit.clip_end,
                words=timing.words,
                aggressiveness=level,
                platform=platform,
            )
            candidate = validate(draft, ctx)
            if candidate.ok:
                result = candidate
                if level != aggressiveness:
                    fixes.append(
                        f'Used "{level}" cuts: "{aggressiveness}" made the clip too short for the brief.'
                    )
                break
            level = lighter(level)
        final, moments, image_cost = None, None, 0.0
        if result is not None:
            edl = result.edl
            edl.meta.shot_seconds, edl.meta.split_screen = pacing, split
            emphasis = set(edl.subtitles.emphasis) or emphasis_guess(timing.words)
            if ctx.rules.allow_edits:
                edl.shots = plan_shots(edl, timing.words, faces, emphasis)
            else:  # no punch-ins: reframing only
                edl.shots = [
                    shot.model_copy(
                        update={"framing": shot.framing.model_copy(update={"zoom": 1.0})}
                    )
                    for shot in plan_shots(edl, timing.words, faces, set())
                ]
            final = validate(edl, ctx)
            if not final.ok:  # shots never break a valid edit; keep the unshot one
                fixes.append("Shot planning was skipped: " + " ".join(final.errors)[:300])
                final = result
            fixes += final.fixes
            final_edl = final.edl
            if mode == "ai" and want_broll and self.settings.smartedit_max_overlays > 0:
                if not ctx.rules.allow_broll:
                    fixes.append("The brief bans B-roll, so none was added.")
                else:
                    final_edl, moments, image_cost, broll_models, notes = self.add_broll(
                        edit_id, final_edl, timing.words, user_id, campaign_id, ctx.rules,
                        campaign_id is not None,
                    )  # fmt: skip
                    models = list(models) + broll_models
                    fixes += notes
        with self.database.transaction() as db:
            edit = db.get(EditRecord, edit_id)
            if edit is None or edit.lease_owner != self.owner:
                return
            cost = image_cost
            for model in models:
                usage = getattr(model, "usage", None)
                record_tokens(db, user_id, "smart_edit_draft", usage, self.now())
                cost += getattr(usage, "cost", 0) or 0
            if variant_id and cost:
                record_cost(db, user_id, "smart_edit", "ai", cost, self.now(), variant_id)
            if final is None:
                edit.status = "failed"
                edit.error = "No edit of this clip fits the brief's length."
            else:
                if moments is not None:
                    edit.moments = moments
                if style and style in subtitle_styles():
                    final_edl.subtitles.preset = style
                save_version(
                    db, edit, final_edl, author, fixes, self.now(), model_used, round(cost, 6)
                )
                edit.status, edit.error, edit.attempts = "ready", None, 0
            variant_ready(db, edit, final is not None, edit.error, self.now())
            edit.lease_owner = edit.lease_until = None
            edit.updated_at = self.now()

    # ---------- rendering ----------

    def render_one(self, edit_id: str) -> None:
        with self.database.transaction() as db:
            edit = db.get(EditRecord, edit_id)
            quality = QUALITIES[edit.render_quality or "preview"]
            job = render_inputs(
                db, self.settings, self.campaigns, edit, edit.render_version, quality
            )
            version = edit.render_version
            if quality.name == "preview":
                cached = (
                    edit.preview_key == job.key
                    and edit.preview_name
                    and (preview_dir(self.settings) / edit.preview_name).is_file()
                )
            else:
                previous = db.get(RenderRecord, edit.render_id) if edit.render_id else None
                cached = (
                    edit.final_key == job.key
                    and previous is not None
                    and (self.settings.media_dir / "renders" / previous.storedName).is_file()
                )
            if cached:  # same inputs, same video: reuse it
                edit.preview_version = (
                    version if quality.name == "preview" else edit.preview_version
                )
                self.done(edit, 0.0, cached=True)
                return
        if quality.name == "preview":
            root = preview_dir(self.settings)
            name = f"{edit_id}-v{version}.mp4"
            seconds, _ = job.render(self.settings, root / name)
            with self.database.transaction() as db:
                edit = db.get(EditRecord, edit_id)
                if edit is None or edit.lease_owner != self.owner:
                    (root / name).unlink(missing_ok=True)
                    return
                old = edit.preview_name
                edit.preview_name, edit.preview_version = name, version
                edit.preview_key, edit.preview_created_at = job.key, self.now()
                self.done(edit, seconds)
            if old and old != name:
                (root / old).unlink(missing_ok=True)
            return
        render_id = "rnd_" + uuid.uuid4().hex
        destination = (self.settings.media_dir / "renders").resolve() / (render_id + ".mp4")
        seconds, snapshot = job.render(self.settings, destination)
        from .quality import run_all

        checks = run_all(
            destination,
            ffmpeg_path(self.settings.ffmpeg_binary),
            job.edl,
            job.faces,
            job.sizes,
            snapshot,
        )
        with self.database.transaction() as db:
            edit = db.get(EditRecord, edit_id)
            project = db.get(ProjectRecord, edit.project_id) if edit else None
            if edit is None or project is None or edit.lease_owner != self.owner:
                destination.unlink(missing_ok=True)
                return
            job.record(
                db, self.settings, project, render_id, destination, snapshot, version, self.now()
            )
            project.renderCount += 1
            edit.render_id, edit.final_key = render_id, job.key
            edit.render_checks = checks
            self.done(edit, seconds)

    def done(self, edit: EditRecord, seconds: float, cached: bool = False) -> None:
        edit.render_status, edit.render_error = "done", None
        edit.render_cached = cached
        if not cached:
            # Local FFmpeg renders cost nothing but time; both are kept per clip.
            edit.render_seconds, edit.render_cost_usd = round(seconds, 2), 0.0
        edit.lease_owner = edit.lease_until = None
        edit.attempts = 0
        edit.updated_at = self.now()
