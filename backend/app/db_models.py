"""Portable SQLAlchemy records; API payload models remain in models.py.

Scalar fields used for ownership, lifecycle and accounting are normal columns.
Transcript segments and analysis results are JSON documents, replaced atomically.
No backend-specific JSON operators, enum types, or upsert syntax are used.
"""

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    def as_dict(self) -> dict:
        return {prop.key: getattr(self, prop.key) for prop in self.__mapper__.column_attrs}

    def update(self, **values):
        for key, value in values.items():
            setattr(self, key, value)


class DatabaseState(Base):
    __tablename__ = "database_state"
    id: Mapped[int] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, default=0)
    demoSeeded: Mapped[bool] = mapped_column("demo_seeded", Boolean, default=False)


class UserRecord(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("limit_minutes >= 0", name="ck_user_allowance"),
        Index("ux_users_google_sub", "google_sub", unique=True),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    displayName: Mapped[str] = mapped_column("display_name", String(255))
    role: Mapped[str] = mapped_column(String(20))
    invited: Mapped[bool] = mapped_column(Boolean)
    active: Mapped[bool] = mapped_column(Boolean)
    limitMinutes: Mapped[int] = mapped_column("limit_minutes", Integer)
    unlimitedUsage: Mapped[bool] = mapped_column("unlimited_usage", Boolean, default=False)
    passwordHash: Mapped[str] = mapped_column("password_hash", String(255))
    # Google account subject: the stable identity; email is profile data only.
    googleSub: Mapped[str | None] = mapped_column("google_sub", String(255))
    avatarUrl: Mapped[str | None] = mapped_column("avatar_url", Text)
    # Monthly AI actions; null uses AI_MONTHLY_ACTIONS (unlimitedUsage lifts both limits).
    aiLimitMonthly: Mapped[int | None] = mapped_column("ai_limit_monthly", Integer)


class TokenRecord(Base):
    __tablename__ = "auth_tokens"
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    userId: Mapped[str] = mapped_column("user_id", ForeignKey("users.id"), index=True)
    expiresAt: Mapped[int] = mapped_column("expires_at", BigInteger, index=True)
    # Set for short-lived cookie access tokens; null for API bearer tokens.
    sessionId: Mapped[str | None] = mapped_column("session_id", String(40), index=True)


class AuthSessionRecord(Base):
    """One signed-in browser. Access and refresh tokens rotate within it."""

    __tablename__ = "auth_sessions"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    userId: Mapped[str] = mapped_column("user_id", ForeignKey("users.id"), index=True)
    csrfToken: Mapped[str] = mapped_column("csrf_token", String(64))
    method: Mapped[str] = mapped_column(String(20))
    createdAt: Mapped[int] = mapped_column("created_at", BigInteger)
    expiresAt: Mapped[int] = mapped_column("expires_at", BigInteger, index=True)
    revokedAt: Mapped[int | None] = mapped_column("revoked_at", BigInteger)


class RefreshTokenRecord(Base):
    __tablename__ = "auth_refresh_tokens"
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    sessionId: Mapped[str] = mapped_column("session_id", ForeignKey("auth_sessions.id"), index=True)
    expiresAt: Mapped[int] = mapped_column("expires_at", BigInteger)
    # A token is usable once; presenting a used token revokes the whole session.
    usedAt: Mapped[int | None] = mapped_column("used_at", BigInteger)


class LoginStateRecord(Base):
    """One pending Google sign-in, bound to the browser that started it."""

    __tablename__ = "auth_login_states"
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    browserDigest: Mapped[str] = mapped_column("browser_digest", String(64))
    nonce: Mapped[str] = mapped_column(String(64))
    verifier: Mapped[str] = mapped_column(String(128))
    expiresAt: Mapped[int] = mapped_column("expires_at", BigInteger, index=True)


class ProjectRecord(Base):
    __tablename__ = "projects"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    userId: Mapped[str] = mapped_column("user_id", ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    sourceType: Mapped[str] = mapped_column("source_type", String(20))
    status: Mapped[str] = mapped_column(String(20), index=True)
    sourceReady: Mapped[bool] = mapped_column("source_ready", Boolean)
    durationSec: Mapped[float] = mapped_column("duration_sec", Float)
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    fps: Mapped[float] = mapped_column(Float)
    sizeBytes: Mapped[int] = mapped_column("size_bytes", BigInteger)
    language: Mapped[str | None] = mapped_column(String(40))
    goal: Mapped[str | None] = mapped_column(String(20))
    instruction: Mapped[str] = mapped_column(Text)
    avoid: Mapped[list] = mapped_column(JSON)
    createdAt: Mapped[int] = mapped_column("created_at", BigInteger, index=True)
    suggestionCount: Mapped[int] = mapped_column("suggestion_count", Integer)
    renderCount: Mapped[int] = mapped_column("render_count", Integer)
    sourceExpiresAt: Mapped[int | None] = mapped_column("source_expires_at", BigInteger)
    sourceExpired: Mapped[bool] = mapped_column("source_expired", Boolean)
    analysisExpiresAt: Mapped[int | None] = mapped_column("analysis_expires_at", BigInteger)
    historyExpiresAt: Mapped[int] = mapped_column("history_expires_at", BigInteger)
    clipsStale: Mapped[bool] = mapped_column("clips_stale", Boolean)
    failureCode: Mapped[str | None] = mapped_column("failure_code", String(60))
    regenError: Mapped[str | None] = mapped_column("regen_error", String(60))
    transcriptRevision: Mapped[int | None] = mapped_column("transcript_revision", Integer)
    # Current run is a pointer within this project's retained analysis documents.
    currentRunId: Mapped[str | None] = mapped_column("current_run_id", String(40))


class UploadRecord(Base):
    __tablename__ = "uploads"
    uploadId: Mapped[str] = mapped_column("upload_id", String(40), primary_key=True)
    projectId: Mapped[str] = mapped_column("project_id", ForeignKey("projects.id"), index=True)
    userId: Mapped[str] = mapped_column("user_id", ForeignKey("users.id"), index=True)
    uploadUrl: Mapped[str] = mapped_column("upload_url", Text)
    expiresAt: Mapped[int] = mapped_column("expires_at", BigInteger)
    storedName: Mapped[str | None] = mapped_column("stored_name", String(80))
    contentType: Mapped[str | None] = mapped_column("content_type", String(128))


class RenderRecord(Base):
    __tablename__ = "renders"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    projectId: Mapped[str] = mapped_column("project_id", ForeignKey("projects.id"), index=True)
    userId: Mapped[str] = mapped_column("user_id", ForeignKey("users.id"), index=True)
    clipId: Mapped[str] = mapped_column("clip_id", String(40))
    storedName: Mapped[str] = mapped_column("stored_name", String(80))
    fileName: Mapped[str] = mapped_column("file_name", String(255))
    resolution: Mapped[int] = mapped_column(Integer)
    durationSec: Mapped[float] = mapped_column("duration_sec", Float)
    sizeBytes: Mapped[int] = mapped_column("size_bytes", BigInteger)
    createdAt: Mapped[int] = mapped_column("created_at", BigInteger, index=True)
    expiresAt: Mapped[int] = mapped_column("expires_at", BigInteger, index=True)
    framing: Mapped[str | None] = mapped_column(String(10))
    # Snapshot of the burned-in captions ({preset, clipStart, chunks}) for SRT/ASS export.
    captions: Mapped[dict | None] = mapped_column(JSON)
    # A burned-in campaign disclosure: {text, start, end} in seconds from the clip start.
    disclosure: Mapped[dict | None] = mapped_column(JSON)
    # Smart Edit renders: the edit and EDL version this render was made from.
    editId: Mapped[str | None] = mapped_column("edit_id", String(40))
    editVersion: Mapped[int | None] = mapped_column("edit_version", Integer)


class CaptionTrackRecord(Base):
    """Creator-edited captions for one suggested clip; absent until first saved."""

    __tablename__ = "caption_tracks"
    projectId: Mapped[str] = mapped_column(
        "project_id", ForeignKey("projects.id"), primary_key=True
    )
    clipId: Mapped[str] = mapped_column("clip_id", String(40), primary_key=True)
    preset: Mapped[str] = mapped_column(String(40))
    keepFillers: Mapped[bool] = mapped_column("keep_fillers", Boolean)
    edited: Mapped[bool] = mapped_column(Boolean)
    transcriptRevision: Mapped[int] = mapped_column("transcript_revision", Integer)
    chunks: Mapped[list] = mapped_column(JSON)
    updatedAt: Mapped[int] = mapped_column("updated_at", BigInteger)


class TranscriptRecord(Base):
    __tablename__ = "transcripts"
    projectId: Mapped[str] = mapped_column(
        "project_id", ForeignKey("projects.id"), primary_key=True
    )
    language: Mapped[str] = mapped_column(String(40))
    revision: Mapped[int] = mapped_column(Integer)
    userCorrected: Mapped[bool] = mapped_column("user_corrected", Boolean)
    segments: Mapped[list] = mapped_column(JSON)
    # SHA-256 of the source file; links the record to its reusable transcript cache file.
    sourceDigest: Mapped[str | None] = mapped_column("source_digest", String(64))


class StoryRecord(Base):
    """A Story Mode project. `document` is the editable project file: request, script,
    voice and scene timings, and (in later steps) background, music and style."""

    __tablename__ = "story_projects"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    userId: Mapped[str] = mapped_column("user_id", ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(20))
    revision: Mapped[int] = mapped_column(Integer)
    document: Mapped[dict] = mapped_column(JSON)
    createdAt: Mapped[int] = mapped_column("created_at", BigInteger, index=True)
    updatedAt: Mapped[int] = mapped_column("updated_at", BigInteger)
    # Background voice generation (status "voicing"): processing-worker lease and progress.
    leaseOwner: Mapped[str | None] = mapped_column("lease_owner", String(40))
    leaseUntil: Mapped[int | None] = mapped_column("lease_until", BigInteger)
    attempts: Mapped[int | None] = mapped_column(Integer)
    progress: Mapped[float | None] = mapped_column(Float)


class WorkerHeartbeatRecord(Base):
    """A running processing worker that can run Story Mode jobs, seen recently.

    Lets the API tell a creator "no worker is running" instead of waiting forever,
    e.g. when an old worker from before a code update is still the only one."""

    __tablename__ = "worker_heartbeats"
    owner: Mapped[str] = mapped_column(String(40), primary_key=True)
    startedAt: Mapped[int] = mapped_column("started_at", BigInteger)
    seenAt: Mapped[int] = mapped_column("seen_at", BigInteger, index=True)


class AnalysisRunRecord(Base):
    __tablename__ = "analysis_runs"
    runId: Mapped[str] = mapped_column("run_id", String(40), primary_key=True)
    projectId: Mapped[str] = mapped_column("project_id", ForeignKey("projects.id"), index=True)
    goal: Mapped[str] = mapped_column(String(20))
    instruction: Mapped[str] = mapped_column(Text)
    avoid: Mapped[list] = mapped_column(JSON)
    stale: Mapped[bool] = mapped_column(Boolean)
    promptVersion: Mapped[str] = mapped_column("prompt_version", String(60))
    modelName: Mapped[str] = mapped_column("model_name", String(120))
    clips: Mapped[list] = mapped_column(JSON)


class JobRecord(Base):
    __tablename__ = "jobs"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    projectId: Mapped[str] = mapped_column("project_id", ForeignKey("projects.id"), index=True)
    userId: Mapped[str] = mapped_column("user_id", ForeignKey("users.id"), index=True)
    type: Mapped[str] = mapped_column(String(20))
    state: Mapped[str] = mapped_column(String(30), index=True)
    attempt: Mapped[int] = mapped_column(Integer)
    params: Mapped[dict] = mapped_column(JSON)
    stages: Mapped[list] = mapped_column(JSON)
    index: Mapped[int] = mapped_column("stage_index", Integer)
    stageStartedAt: Mapped[int] = mapped_column("stage_started_at", BigInteger)
    startedAt: Mapped[int] = mapped_column("started_at", BigInteger)
    queuedAt: Mapped[int] = mapped_column("queued_at", BigInteger)
    finishedAt: Mapped[int | None] = mapped_column("finished_at", BigInteger)
    failureCode: Mapped[str | None] = mapped_column("failure_code", String(60))
    idempotencyKey: Mapped[str | None] = mapped_column("idempotency_key", String(255))
    # Processing-worker lease and real progress of the current stage (0–1).
    leaseOwner: Mapped[str | None] = mapped_column("lease_owner", String(40))
    leaseUntil: Mapped[int | None] = mapped_column("lease_until", BigInteger)
    stageProgress: Mapped[float | None] = mapped_column("stage_progress", Float)


class ActiveJobRecord(Base):
    __tablename__ = "active_jobs"
    # Portable constraint: at most one active compute job per creator, no partial index.
    userId: Mapped[str] = mapped_column("user_id", ForeignKey("users.id"), primary_key=True)
    jobId: Mapped[str] = mapped_column("job_id", ForeignKey("jobs.id"), unique=True)


class LedgerRecord(Base):
    __tablename__ = "usage_ledger"
    __table_args__ = (
        UniqueConstraint("project_id", "usage_type", name="uq_usage_project_type"),
        CheckConstraint("processed_seconds >= 0", name="ck_usage_processed_seconds"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    userId: Mapped[str] = mapped_column("user_id", ForeignKey("users.id"), index=True)
    projectId: Mapped[str] = mapped_column("project_id", ForeignKey("projects.id"), index=True)
    jobId: Mapped[str | None] = mapped_column("job_id", ForeignKey("jobs.id"))
    usageType: Mapped[str] = mapped_column("usage_type", String(40))
    processedSeconds: Mapped[int] = mapped_column("processed_seconds", BigInteger)
    adjustmentSeconds: Mapped[int] = mapped_column("adjustment_seconds", BigInteger)
    createdAt: Mapped[int] = mapped_column("created_at", BigInteger, index=True)


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"
    userId: Mapped[str] = mapped_column("user_id", ForeignKey("users.id"), primary_key=True)
    projectId: Mapped[str] = mapped_column(
        "project_id", ForeignKey("projects.id"), primary_key=True
    )
    action: Mapped[str] = mapped_column(String(30), primary_key=True)
    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON)
    jobId: Mapped[str] = mapped_column("job_id", ForeignKey("jobs.id"))
    response: Mapped[dict] = mapped_column(JSON)


class LoginThrottleRecord(Base):
    """Failed password logins per account ("account:<email>") or IP ("ip:<address>")."""

    __tablename__ = "login_throttle"
    key: Mapped[str] = mapped_column(String(300), primary_key=True)
    failures: Mapped[int] = mapped_column(Integer)
    windowStart: Mapped[int] = mapped_column("window_start", BigInteger, index=True)
    lockedUntil: Mapped[int | None] = mapped_column("locked_until", BigInteger)


class AiUsageRecord(Base):
    """One AI action counted against the monthly allowance (`counted`), or the tokens a
    model call used (`counted` false), per user."""

    __tablename__ = "ai_usage"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    userId: Mapped[str] = mapped_column("user_id", ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(40))
    counted: Mapped[bool] = mapped_column(Boolean)
    model: Mapped[str | None] = mapped_column(String(200))
    inputTokens: Mapped[int] = mapped_column("input_tokens", Integer, default=0)
    outputTokens: Mapped[int] = mapped_column("output_tokens", Integer, default=0)
    cacheReadTokens: Mapped[int] = mapped_column("cache_read_tokens", Integer, default=0)
    costUsd: Mapped[float | None] = mapped_column("cost_usd", Float)
    createdAt: Mapped[int] = mapped_column("created_at", BigInteger, index=True)
