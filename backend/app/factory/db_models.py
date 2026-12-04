"""Clip Factory tables (additive). Each stage keeps its state on its own rows, claimed
with leases like the other workers, so a restarted runner continues where it stopped."""

from sqlalchemy import (
    JSON,
    BigInteger,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db_models import Base


class WatchFolderRecord(Base):
    """A folder (local path, or an S3/Spaces bucket prefix) whose new videos become a
    campaign's footage. S3 credentials come from the environment, never the database."""

    __tablename__ = "watch_folders"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    campaign_id: Mapped[str] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(10))  # local | s3
    path: Mapped[str] = mapped_column(Text)  # local directory, or bucket name
    prefix: Mapped[str | None] = mapped_column(Text)
    endpoint_url: Mapped[str | None] = mapped_column(Text)  # e.g. DigitalOcean Spaces
    region: Mapped[str | None] = mapped_column(String(40))
    last_scan_at: Mapped[int | None] = mapped_column(BigInteger)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)


class SourceFileRecord(Base):
    """A video found in a watched folder. The content hash means a file is imported (and
    transcribed) once, whatever it is called or wherever it appears again."""

    __tablename__ = "source_files"
    __table_args__ = (UniqueConstraint("user_id", "sha256", name="uq_source_file_content"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    campaign_id: Mapped[str] = mapped_column(String(40), index=True)
    folder_id: Mapped[str | None] = mapped_column(String(40), index=True)
    name: Mapped[str] = mapped_column(Text)
    remote_key: Mapped[str | None] = mapped_column(Text)  # S3 key + ETag seen, to skip re-download
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(BigInteger)
    project_id: Mapped[str | None] = mapped_column(String(40), index=True)
    # imported (project created, transcription queued) | rejected (with error)
    status: Mapped[str] = mapped_column(String(20))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)


class MomentRecord(Base):
    """A ranked candidate moment from moment mining, with its scores and reasons."""

    __tablename__ = "moments"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    campaign_id: Mapped[str] = mapped_column(String(40), index=True)
    project_id: Mapped[str] = mapped_column(String(40), index=True)
    clip_id: Mapped[str] = mapped_column(String(40))  # the matching suggestion in the project
    start: Mapped[float] = mapped_column(Float)
    end: Mapped[float] = mapped_column(Float)
    hook: Mapped[str] = mapped_column(Text)
    hooks: Mapped[list] = mapped_column(JSON)  # on-screen hook lines for variants
    scores: Mapped[dict] = mapped_column(JSON)  # hook, clarity, campaign_fit, length_fit (0–10)
    score: Mapped[float] = mapped_column(Float, index=True)  # weighted total (0–10)
    reason: Mapped[str] = mapped_column(Text)
    tier: Mapped[str] = mapped_column(String(10))  # cheap | escalated
    rank: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))  # candidate | approved | rejected
    # Human review: null (not reviewed) | accepted (one variant chosen) | rejected
    review_status: Mapped[str | None] = mapped_column(String(20), index=True)
    created_at: Mapped[int] = mapped_column(BigInteger)


class VariantRecord(Base):
    """One way of cutting an approved moment. All variants of a moment share its source
    range, so fingerprinting treats them as one clip: one is scheduled, never several."""

    __tablename__ = "variants"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    moment_id: Mapped[str] = mapped_column(ForeignKey("moments.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    campaign_id: Mapped[str] = mapped_column(String(40), index=True)
    project_id: Mapped[str] = mapped_column(String(40), index=True)
    number: Mapped[int] = mapped_column(Integer)
    hook_text: Mapped[str] = mapped_column(Text)
    caption_preset: Mapped[str] = mapped_column(String(40))
    start: Mapped[float] = mapped_column(Float)
    end: Mapped[float] = mapped_column(Float)
    opening_offset: Mapped[float] = mapped_column(Float)
    # queued | rendering | rendered | failed
    status: Mapped[str] = mapped_column(String(20), index=True)
    render_id: Mapped[str | None] = mapped_column(String(40))
    backend: Mapped[str | None] = mapped_column(String(20))
    render_seconds: Mapped[float | None] = mapped_column(Float)
    cost_usd: Mapped[float | None] = mapped_column(Float)
    attempts: Mapped[int] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    lease_owner: Mapped[str | None] = mapped_column(String(40))
    lease_until: Mapped[int | None] = mapped_column(BigInteger, index=True)
    # Automatic QA: null (not checked yet) | checking | passed | discarded
    qa_status: Mapped[str | None] = mapped_column(String(20), index=True)
    qa_reasons: Mapped[list | None] = mapped_column(JSON)
    qa_fixes: Mapped[int | None] = mapped_column(Integer)  # automatic re-renders so far
    # Human review: null (waiting) | approved (the one to schedule) | not_chosen | rejected
    review_status: Mapped[str | None] = mapped_column(String(20), index=True)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class ReviewDecisionRecord(Base):
    """One review decision, kept as history: what was decided, why, and how long the
    clip was on screen. Rejection reasons and timings feed the learning loop."""

    __tablename__ = "review_decisions"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    campaign_id: Mapped[str] = mapped_column(String(40), index=True)
    moment_id: Mapped[str] = mapped_column(ForeignKey("moments.id", ondelete="CASCADE"), index=True)
    variant_id: Mapped[str | None] = mapped_column(String(40))
    decision: Mapped[str] = mapped_column(String(10))  # approve | reject | edit
    reason: Mapped[str | None] = mapped_column(String(30))  # quick rejection reason
    note: Mapped[str | None] = mapped_column(Text)
    ms_on_clip: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[int] = mapped_column(BigInteger, index=True)


class QAResultRecord(Base):
    """One automatic QA check of one render of a variant."""

    __tablename__ = "qa_results"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    variant_id: Mapped[str] = mapped_column(
        ForeignKey("variants.id", ondelete="CASCADE"), index=True
    )
    render_id: Mapped[str | None] = mapped_column(String(40))
    check: Mapped[str] = mapped_column(String(30))
    status: Mapped[str] = mapped_column(String(10))  # pass | fixed | fail
    detail: Mapped[str] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)


class CostRecord(Base):
    """Money spent per day and stage (AI tokens, GPU/remote render time)."""

    __tablename__ = "factory_costs"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    day: Mapped[str] = mapped_column(String(10), index=True)  # UTC date
    stage: Mapped[str] = mapped_column(String(20))  # mining | render | qa | …
    kind: Mapped[str] = mapped_column(String(10))  # ai | gpu | cpu
    amount_usd: Mapped[float] = mapped_column(Float)
    ref_id: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[int] = mapped_column(BigInteger)


class AccountLimitRecord(Base):
    """Mandatory posting limits for one posting account (a connected account, or a
    platform + handle posted from by hand), shared by every campaign it posts for."""

    __tablename__ = "account_limits"
    __table_args__ = (UniqueConstraint("user_id", "account_key", name="uq_account_limit"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    account_key: Mapped[str] = mapped_column(
        String(300)
    )  # social:<id> | handle:<platform>:<handle>
    platform: Mapped[str] = mapped_column(String(16))
    label: Mapped[str] = mapped_column(String(200))
    daily_cap: Mapped[int] = mapped_column(Integer)
    min_spacing_minutes: Mapped[int] = mapped_column(Integer)
    window_start: Mapped[str] = mapped_column(String(5))  # local HH:MM
    window_end: Mapped[str] = mapped_column(String(5))
    timezone: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[int] = mapped_column(BigInteger)


class ScheduleSlotRecord(Base):
    """An approved cut assigned to an account and time: posted through the platform API
    (a scheduled publish job) or as a manual bundle the creator posts and links back."""

    __tablename__ = "schedule_slots"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    campaign_id: Mapped[str] = mapped_column(String(40), index=True)
    campaign_account_id: Mapped[str] = mapped_column(String(40), index=True)
    account_key: Mapped[str] = mapped_column(String(300), index=True)
    platform: Mapped[str] = mapped_column(String(16))
    variant_id: Mapped[str] = mapped_column(String(40), index=True)
    render_id: Mapped[str] = mapped_column(String(40))
    slot_at: Mapped[int] = mapped_column(BigInteger, index=True)
    method: Mapped[str] = mapped_column(String(10))  # api | manual
    caption: Mapped[str] = mapped_column(Text)
    metadata_json: Mapped[dict] = mapped_column(JSON)  # the platform fields used
    # scheduled | posted | failed | canceled   (manual slots wait as "scheduled")
    status: Mapped[str] = mapped_column(String(20), index=True)
    publish_batch_id: Mapped[str | None] = mapped_column(String(40))
    campaign_post_id: Mapped[str | None] = mapped_column(String(40))
    live_url: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class SubmissionRecord(Base):
    """A live post to submit to its campaign (Content Rewards, Vyro, …) and what came of it."""

    __tablename__ = "submissions"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    campaign_id: Mapped[str] = mapped_column(String(40), index=True)
    campaign_post_id: Mapped[str] = mapped_column(String(40), unique=True)
    slot_id: Mapped[str | None] = mapped_column(String(40))
    platform: Mapped[str] = mapped_column(String(16))
    live_url: Mapped[str] = mapped_column(Text)
    # ready (to submit) | submitted | approved | rejected | appealed
    status: Mapped[str] = mapped_column(String(20), index=True)
    submitted_at: Mapped[int | None] = mapped_column(BigInteger)
    rejection_reason: Mapped[str | None] = mapped_column(Text)
    payout_usd: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class MetricSnapshotRecord(Base):
    """Views (and retention, where the platform reports it) of one live post at one time,
    from the platform's official API for the creator's own account, or typed in."""

    __tablename__ = "metric_snapshots"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    submission_id: Mapped[str] = mapped_column(
        ForeignKey("submissions.id", ondelete="CASCADE"), index=True
    )
    source: Mapped[str] = mapped_column(String(10))  # api | manual
    views: Mapped[int] = mapped_column(BigInteger)
    avg_view_percentage: Mapped[float | None] = mapped_column(Float)
    captured_at: Mapped[int] = mapped_column(BigInteger, index=True)


class WorkSessionRecord(Base):
    """Time spent on a campaign (start/stop timer), for earnings per hour."""

    __tablename__ = "work_sessions"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    campaign_id: Mapped[str] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    started_at: Mapped[int] = mapped_column(BigInteger, index=True)
    ended_at: Mapped[int | None] = mapped_column(BigInteger)


class FactoryPreferencesRecord(Base):
    """Per-creator factory preferences."""

    __tablename__ = "factory_preferences"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    # Campaigns earning less per tracked hour than this are deprioritised (null = off).
    min_earnings_per_hour: Mapped[float | None] = mapped_column(Float)
    # Daily spending caps (UTC day); null = the FACTORY_DAILY_*_USD defaults.
    daily_ai_cap_usd: Mapped[float | None] = mapped_column(Float)
    daily_gpu_cap_usd: Mapped[float | None] = mapped_column(Float)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class PatternWeightRecord(Base):
    """What has worked: average views of posts with one trait relative to all posts."""

    __tablename__ = "pattern_weights"
    __table_args__ = (UniqueConstraint("user_id", "dimension", "value", name="uq_pattern"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    # hook_type | length | caption_style | platform | post_hour
    dimension: Mapped[str] = mapped_column(String(20))
    value: Mapped[str] = mapped_column(String(60))
    posts: Mapped[int] = mapped_column(Integer)
    avg_views: Mapped[float] = mapped_column(Float)
    lift: Mapped[float] = mapped_column(Float)  # avg_views / overall average
    updated_at: Mapped[int] = mapped_column(BigInteger)


class OpsEventRecord(Base):
    """Something the factory stopped for or failed at: budget breakers, render pauses,
    crashes. Shown on the ops dashboard; also deduplicates alerts."""

    __tablename__ = "ops_events"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(
        String(30)
    )  # budget_ai | budget_gpu | renders_paused | failure | crash
    day: Mapped[str] = mapped_column(String(10))
    message: Mapped[str] = mapped_column(String(500))
    until: Mapped[int | None] = mapped_column(BigInteger)  # pauses: when work resumes
    created_at: Mapped[int] = mapped_column(BigInteger, index=True)
    resolved_at: Mapped[int | None] = mapped_column(BigInteger)


class FactoryRunRecord(Base):
    """One `make factory` process: its heartbeat for the dashboard."""

    __tablename__ = "factory_runs"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    started_at: Mapped[int] = mapped_column(BigInteger, index=True)
    last_pass_at: Mapped[int | None] = mapped_column(BigInteger)
    passes: Mapped[int] = mapped_column(Integer, default=0)
    stop_at: Mapped[int | None] = mapped_column(BigInteger)
    stopped_at: Mapped[int | None] = mapped_column(BigInteger)
    last_error: Mapped[str | None] = mapped_column(String(500))
