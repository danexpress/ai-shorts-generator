"""Clip Factory API: watched folders, sources, moments, variants and today's cost."""

import re
import time

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select

from ..campaigns.db_models import CampaignRecord
from ..campaigns.gate import campaign_view
from ..db_models import ProjectRecord, TranscriptRecord
from ..errors import ApiError
from ..social.models import SocialInput
from ..store import oid
from .costs import spent_today
from .db_models import (
    MomentRecord,
    QAResultRecord,
    SourceFileRecord,
    VariantRecord,
    WatchFolderRecord,
)
from .intake import Intake, resolve_local
from .pipeline import approve


class FactoryFolderRequest(SocialInput):
    campaignId: str = Field(min_length=1, max_length=40)
    kind: str = Field(pattern="^(local|s3)$")
    path: str = Field(min_length=1, max_length=1000)  # folder under the root, or bucket
    prefix: str | None = Field(default=None, max_length=500)
    endpointUrl: str | None = Field(default=None, max_length=500)
    region: str | None = Field(default=None, max_length=40)

    @model_validator(mode="after")
    def s3_fields(self):
        if self.kind == "s3" and not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", self.path):
            raise ValueError("Use a valid bucket name")
        if self.endpointUrl and not self.endpointUrl.startswith("https://"):
            raise ValueError("The S3 endpoint must be https")
        return self


class FactoryFolderView(BaseModel):
    id: str
    campaign_id: str
    kind: str
    path: str
    prefix: str | None
    endpoint_url: str | None
    last_scan_at: int | None
    last_error: str | None


class FactoryVariantView(BaseModel):
    id: str
    number: int
    hook_text: str
    caption_preset: str
    start: float
    end: float
    opening_offset: float
    status: str
    render_id: str | None
    backend: str | None
    render_seconds: float | None
    cost_usd: float | None
    error: str | None
    qa_status: str | None = None
    qa_reasons: list[str] | None = None


class FactoryQAResult(BaseModel):
    check: str
    status: str
    detail: str
    render_id: str | None
    created_at: int


class FactoryMomentView(BaseModel):
    id: str
    project_id: str
    campaign_id: str
    start: float
    end: float
    hook: str
    hooks: list[str]
    scores: dict
    score: float
    reason: str
    tier: str
    rank: int
    status: str
    variants: list[FactoryVariantView]


class FactorySourceView(BaseModel):
    id: str
    campaign_id: str
    name: str
    status: str
    error: str | None
    project_id: str | None
    project_status: str | None
    moments: int
    created_at: int


class FactoryOverview(BaseModel):
    folders: list[FactoryFolderView]
    sources: list[FactorySourceView]
    stages: dict[str, int]
    cost_today_usd: float
    watch_root: str


FOLDER_FIELDS = (
    "id",
    "campaign_id",
    "kind",
    "path",
    "prefix",
    "endpoint_url",
    "last_scan_at",
    "last_error",
)
VARIANT_FIELDS = tuple(FactoryVariantView.model_fields)
MOMENT_FIELDS = tuple(f for f in FactoryMomentView.model_fields if f != "variants")


class FactoryService:
    def __init__(self, database, settings, clock=time.time):
        self.database, self.settings, self.clock = database, settings, clock
        self.intake = Intake(database, settings, clock)

    def now(self):
        return int(self.clock() * 1000)

    def overview(self, user_id, campaign_id=None) -> dict:
        with self.database.transaction() as db:

            def mine(model, *where):
                query = select(model).where(model.user_id == user_id, *where)
                if campaign_id:
                    query = query.where(model.campaign_id == campaign_id)
                return query

            folders = [
                {k: getattr(f, k) for k in FOLDER_FIELDS}
                for f in db.scalars(mine(WatchFolderRecord))
            ]
            sources = []
            for record in db.scalars(
                mine(SourceFileRecord).order_by(SourceFileRecord.created_at.desc()).limit(200)
            ):
                project = db.get(ProjectRecord, record.project_id) if record.project_id else None
                sources.append(
                    {
                        "id": record.id,
                        "campaign_id": record.campaign_id,
                        "name": record.name,
                        "status": record.status,
                        "error": record.error,
                        "project_id": record.project_id,
                        "project_status": project.status if project else None,
                        "moments": db.scalar(
                            select(func.count(MomentRecord.id)).where(
                                MomentRecord.project_id == record.project_id
                            )
                        )
                        if record.project_id
                        else 0,
                        "created_at": record.created_at,
                    }
                )
            stages = {}
            for status, count in db.execute(
                select(VariantRecord.status, func.count(VariantRecord.id))
                .where(
                    VariantRecord.user_id == user_id,
                    *([VariantRecord.campaign_id == campaign_id] if campaign_id else []),
                )
                .group_by(VariantRecord.status)
            ):
                stages["variants_" + status] = count
            for status, count in db.execute(
                select(VariantRecord.qa_status, func.count(VariantRecord.id))
                .where(
                    VariantRecord.user_id == user_id,
                    VariantRecord.qa_status.is_not(None),
                    *([VariantRecord.campaign_id == campaign_id] if campaign_id else []),
                )
                .group_by(VariantRecord.qa_status)
            ):
                stages["qa_" + status] = count
            for status, count in db.execute(
                select(MomentRecord.status, func.count(MomentRecord.id))
                .where(
                    MomentRecord.user_id == user_id,
                    *([MomentRecord.campaign_id == campaign_id] if campaign_id else []),
                )
                .group_by(MomentRecord.status)
            ):
                stages["moments_" + status] = count
            for source in sources:
                key = "sources_" + (
                    "mining"
                    if source["project_status"] in ("transcribing", "analyzing")
                    else "ready"
                    if source["project_status"] == "ready"
                    else source["status"]
                )
                stages[key] = stages.get(key, 0) + 1
            return {
                "folders": folders,
                "sources": sources,
                "stages": stages,
                "cost_today_usd": round(spent_today(db, user_id, self.now()), 4),
                "watch_root": str(self.intake_root()),
            }

    def intake_root(self):
        from .intake import watch_root

        return watch_root(self.settings)

    def add_folder(self, user_id, body: FactoryFolderRequest) -> dict:
        with self.database.transaction() as db:
            campaign = db.get(CampaignRecord, body.campaignId)
            if not campaign or campaign.user_id != user_id:
                raise ApiError("NOT_FOUND", "Campaign not found.", 404)
            path = body.path.strip()
            if body.kind == "local":
                path = str(resolve_local(path, self.settings))
            db.add(
                WatchFolderRecord(
                    id=oid("wfold"),
                    user_id=user_id,
                    campaign_id=campaign.id,
                    kind=body.kind,
                    path=path,
                    prefix=(body.prefix or "").strip() or None,
                    endpoint_url=body.endpointUrl,
                    region=body.region,
                    created_at=self.now(),
                )
            )
        return self.overview(user_id)

    def remove_folder(self, user_id, folder_id) -> dict:
        with self.database.transaction() as db:
            folder = db.get(WatchFolderRecord, folder_id)
            if not folder or folder.user_id != user_id:
                raise ApiError("NOT_FOUND", "Watched folder not found.", 404)
            db.delete(folder)
        return self.overview(user_id)

    def scan(self, user_id) -> dict:
        self.intake.scan()
        return self.overview(user_id)

    def moments(self, user_id, project_id) -> list[dict]:
        with self.database.transaction() as db:
            project = db.get(ProjectRecord, project_id)
            if not project or project.userId != user_id:
                raise ApiError("NOT_FOUND", "Project not found.", 404)
            result = []
            for m in db.scalars(
                select(MomentRecord)
                .where(MomentRecord.project_id == project_id)
                .order_by(MomentRecord.rank)
            ):
                variants = db.scalars(
                    select(VariantRecord)
                    .where(VariantRecord.moment_id == m.id)
                    .order_by(VariantRecord.number)
                )
                result.append(
                    {
                        **{k: getattr(m, k) for k in MOMENT_FIELDS},
                        "variants": [{k: getattr(v, k) for k in VARIANT_FIELDS} for v in variants],
                    }
                )
            return result

    def approve_moment(self, user_id, moment_id) -> list[dict]:
        with self.database.transaction() as db:
            moment = db.get(MomentRecord, moment_id)
            if not moment or moment.user_id != user_id:
                raise ApiError("NOT_FOUND", "Moment not found.", 404)
            campaign = db.get(CampaignRecord, moment.campaign_id)
            if not campaign:
                raise ApiError("NOT_FOUND", "The moment's campaign was deleted.", 404)
            transcript = db.get(TranscriptRecord, moment.project_id)
            if not transcript:
                raise ApiError("ASSET_EXPIRED", "The transcript has expired.", 410)
            approve(
                db,
                self.settings,
                moment,
                transcript.segments,
                campaign_view(db, campaign),
                self.now(),
            )
            project_id = moment.project_id
        return self.moments(user_id, project_id)


def qa_results(service, user_id, variant_id) -> list[dict]:
    with service.database.transaction() as db:
        variant = db.get(VariantRecord, variant_id)
        if not variant or variant.user_id != user_id:
            raise ApiError("NOT_FOUND", "Variant not found.", 404)
        return [
            {k: getattr(r, k) for k in ("check", "status", "detail", "render_id", "created_at")}
            for r in db.scalars(
                select(QAResultRecord)
                .where(QAResultRecord.variant_id == variant_id)
                .order_by(QAResultRecord.created_at, QAResultRecord.check)
            )
        ]
