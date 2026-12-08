"""Smart Edit API service and the runner that times words and drafts the first EDL.

Creating a Smart Edit queues it; the processing worker's runner aligns the clip's words
(WhisperX), labels speakers, finds cut candidates and saves version 1, a rule-based
jump-cut EDL. Every later change is a new, validated version; nothing is overwritten.
"""

import hashlib
import json
import logging
import time
import uuid
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import or_, select

from ..campaigns.db_models import CampaignRecord, CampaignSourceRecord
from ..captions.presets import PRESETS
from ..db_models import ProjectRecord, TranscriptRecord, UploadRecord
from ..errors import ApiError
from ..renderer import ffmpeg_path
from ..social.models import SocialInput
from ..store import Store
from ..story import music
from .cutfinder import find_cuts
from .db_models import EditRecord, EditVersionRecord
from .draft import lighter, rules_edl
from .edl import EDL, Context, EditRules, validate
from .timing import TimingFailed, build_aligner, build_embedder, clip_timing

logger = logging.getLogger(__name__)
LEASE_MS = 15 * 60_000
MAX_ATTEMPTS = 3

Aggressiveness = Literal["off", "light", "medium", "high"]
Platform = Literal["any", "shorts", "tiktok", "reels"]


class SmartEditRequest(SocialInput):
    aggressiveness: Aggressiveness = "medium"
    platform: Platform = "any"


class EdlSave(SocialInput):
    edl: dict
    baseVersion: int = Field(ge=0)


class EdlCheck(SocialInput):
    edl: dict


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
    timing: dict | None
    words: list[dict]
    cuts: list[dict]
    version: int
    edl: dict | None
    fixes: list[str]
    createdAt: int
    updatedAt: int


def edl_hash(edl: dict) -> str:
    return hashlib.sha256(json.dumps(edl, sort_keys=True).encode()).hexdigest()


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
        presets=set(PRESETS),
        music_tracks={t["id"] for t in music.available(settings)},
        speakers=set(speakers) if speakers else None,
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


def current_version(db, edit: EditRecord) -> EditVersionRecord | None:
    if not edit.version:
        return None
    return db.scalar(
        select(EditVersionRecord).where(
            EditVersionRecord.edit_id == edit.id, EditVersionRecord.version == edit.version
        )
    )


def view(db, edit: EditRecord) -> dict:
    current = current_version(db, edit)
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
        "timing": edit.timing,
        "words": edit.words or [],
        "cuts": edit.cuts or [],
        "version": edit.version,
        "edl": current.edl if current else None,
        "fixes": current.fixes if current else [],
        "createdAt": edit.created_at,
        "updatedAt": edit.updated_at,
    }


class SmartEditService:
    def __init__(self, database, settings, clock=time.time):
        self.database, self.settings, self.clock = database, settings, clock

    def now(self) -> int:
        return int(self.clock() * 1000)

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
            edit = EditRecord(
                id="sme_" + uuid.uuid4().hex[:24],
                user_id=user_id,
                project_id=project.id,
                clip_id=clip_id,
                clip_start=clip["start"],
                clip_end=clip["end"],
                aggressiveness=body.aggressiveness,
                platform=body.platform,
                status="queued",
                version=0,
                attempts=0,
                created_at=now,
                updated_at=now,
            )
            db.add(edit)
            db.flush()
            return view(db, edit)

    def get(self, user_id: str, edit_id: str) -> dict:
        with self.database.transaction() as db:
            return view(db, self.owned(db, user_id, edit_id))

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
            return view(db, edit)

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
            old = db.scalar(
                select(EditVersionRecord).where(
                    EditVersionRecord.edit_id == edit.id, EditVersionRecord.version == version
                )
            )
            if old is None:
                raise ApiError("NOT_FOUND", f"Version {version} doesn't exist.", 404)
            result = self.validated(db, edit, old.edl)
            if not result.ok:
                raise ApiError("INVALID_EDIT", " ".join(result.errors)[:2000], 422)
            save_version(db, edit, result.edl, "user", result.fixes, self.now())
            return view(db, edit)

    def retry(self, user_id: str, edit_id: str) -> dict:
        with self.database.transaction() as db:
            edit = self.owned(db, user_id, edit_id)
            if edit.status != "failed":
                raise ApiError("INVALID_STATE", "Only a failed Smart Edit can be retried.", 409)
            edit.status, edit.error, edit.attempts = "queued", None, 0
            edit.updated_at = self.now()
            return view(db, edit)


class SmartEditRunner:
    """Times words and drafts version 1 for queued edits (run by the processing worker)."""

    def __init__(self, database, settings, clock=time.time, aligner=None, embedder=None):
        self.database, self.settings, self.clock = database, settings, clock
        self.owner = "smr_" + uuid.uuid4().hex[:20]
        # None: build lazily from settings; False: don't use one (demo processing).
        self._aligner, self._embedder = aligner, embedder

    def now(self) -> int:
        return int(self.clock() * 1000)

    def aligner(self):
        if self._aligner is None:
            self._aligner = build_aligner(self.settings) or False
        return self._aligner or None

    def embedder(self):
        if self._embedder is None:
            self._embedder = build_embedder(self.settings) or False
        return self._embedder or None

    def claim(self) -> str | None:
        now = self.now()
        with self.database.transaction() as db:
            edit = db.scalar(
                select(EditRecord)
                .where(
                    or_(
                        EditRecord.status == "queued",
                        (EditRecord.status == "timing") & (EditRecord.lease_until <= now),
                    )
                )
                .order_by(EditRecord.updated_at)
                .limit(1)
            )
            if edit is None:
                return None
            edit.status, edit.attempts = "timing", edit.attempts + 1
            edit.lease_owner, edit.lease_until = self.owner, now + LEASE_MS
            return edit.id

    def run_once(self) -> bool:
        edit_id = self.claim()
        if edit_id is None:
            return False
        try:
            self.prepare(edit_id)
        except Exception as exc:
            logger.exception("Smart Edit %s failed", edit_id)
            self.fail(edit_id, str(exc) if isinstance(exc, TimingFailed | ApiError) else None)
        return True

    def run(self, limit: int | None = None) -> int:
        done = 0
        while (limit is None or done < limit) and self.run_once():
            done += 1
        return done

    def fail(self, edit_id: str, message: str | None) -> None:
        with self.database.transaction() as db:
            edit = db.get(EditRecord, edit_id)
            if edit is None or edit.lease_owner != self.owner:
                return
            retry = message is None and edit.attempts < MAX_ATTEMPTS
            edit.status = "queued" if retry else "failed"
            edit.error = None if retry else (message or "Smart Edit could not prepare this clip.")
            edit.lease_owner = edit.lease_until = None
            edit.updated_at = self.now()

    def prepare(self, edit_id: str) -> None:
        with self.database.transaction() as db:
            edit = db.get(EditRecord, edit_id)
            project = db.get(ProjectRecord, edit.project_id)
            transcript = db.get(TranscriptRecord, edit.project_id)
            upload = db.scalar(select(UploadRecord).where(UploadRecord.projectId == project.id))
            if transcript is None:
                raise ApiError("INVALID_STATE", "The transcript is no longer available.", 409)
            root = (self.settings.media_dir / "sources").resolve()
            source = (root / upload.storedName).resolve() if upload and upload.storedName else None
            demo = self.settings.processing_mode == "demo"
            if not demo and (source is None or source.parent != root or not source.is_file()):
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
        aligner = None if demo else self.aligner()
        embedder = None if demo else self.embedder()
        timing = clip_timing(
            self.settings,
            ffmpeg=ffmpeg_path(self.settings.ffmpeg_binary),
            aligner=aligner,
            embedder=embedder,
            audio=not demo,
            **args,
        )
        with self.database.transaction() as db:
            edit = db.get(EditRecord, edit_id)
            if edit is None or edit.lease_owner != self.owner:
                return
            edit.words, edit.timing = timing.words, timing.public()
            cuts = find_cuts(timing.words, edit.clip_start, edit.clip_end, edit.aggressiveness)
            edit.cuts = [c.public() for c in cuts]
            ctx = context_for(db, self.settings, edit)
            level, result = edit.aggressiveness, None
            while level is not None:
                draft = rules_edl(
                    **meta,
                    start=edit.clip_start,
                    end=edit.clip_end,
                    words=timing.words,
                    aggressiveness=level,
                    platform=edit.platform,
                )
                result = validate(draft, ctx)
                if result.ok:
                    break
                level = lighter(level)
            if result is None or not result.ok:
                edit.status = "failed"
                edit.error = " ".join(result.errors if result else ["No usable edit."])[:2000]
            else:
                fixes = list(result.fixes)
                if level != edit.aggressiveness:
                    fixes.append(
                        f'Used "{level}" cuts: "{edit.aggressiveness}" made the clip too short '
                        "for the brief."
                    )
                save_version(db, edit, result.edl, "rules", fixes, self.now())
                edit.status, edit.error = "ready", None
            edit.lease_owner = edit.lease_until = None
            edit.updated_at = self.now()
