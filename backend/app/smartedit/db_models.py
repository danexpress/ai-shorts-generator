"""Smart Edit tables (additive)."""

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db_models import Base


class EditRecord(Base):
    """One Smart Edit of a clip: its words, cut candidates and current EDL version.

    status: queued (waiting for word timing) | timing | ready | failed
    """

    __tablename__ = "edits"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    clip_id: Mapped[str] = mapped_column(String(40))  # a suggested clip or a factory variant
    clip_start: Mapped[float] = mapped_column(Float)
    clip_end: Mapped[float] = mapped_column(Float)
    aggressiveness: Mapped[str] = mapped_column(String(10))
    platform: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(20), index=True)
    error: Mapped[str | None] = mapped_column(Text)
    words: Mapped[list | None] = mapped_column(JSON)  # source-time words with ids
    timing: Mapped[dict | None] = mapped_column(JSON)  # method, approximate, speakers, notes
    cuts: Mapped[list | None] = mapped_column(JSON)  # cut candidates
    version: Mapped[int] = mapped_column(Integer)  # current EDL version (0: none yet)
    # rules | ai (an LLM drafts hook, keep and emphasis; one AI action per draft)
    draft_mode: Mapped[str | None] = mapped_column(String(10))
    shot_seconds: Mapped[float | None] = mapped_column(Float)  # pacing; None: platform's
    split_screen: Mapped[bool | None] = mapped_column(Boolean)
    faces: Mapped[dict | None] = mapped_column(JSON)  # {samples, people} for reframing
    # Rendering: queued | rendering | done | failed, for one quality and EDL version.
    render_status: Mapped[str | None] = mapped_column(String(20), index=True)
    render_quality: Mapped[str | None] = mapped_column(String(10))
    render_version: Mapped[int | None] = mapped_column(Integer)
    render_error: Mapped[str | None] = mapped_column(Text)
    render_seconds: Mapped[float | None] = mapped_column(Float)
    render_id: Mapped[str | None] = mapped_column(String(40))  # the latest final render
    preview_name: Mapped[str | None] = mapped_column(String(80))
    preview_version: Mapped[int | None] = mapped_column(Integer)
    preview_created_at: Mapped[int | None] = mapped_column(BigInteger)
    # Render cache: what the last preview and final render were made from (a hash).
    preview_key: Mapped[str | None] = mapped_column(String(64))
    final_key: Mapped[str | None] = mapped_column(String(64))
    render_cached: Mapped[bool | None] = mapped_column(Boolean)  # the last render was reused
    render_cost_usd: Mapped[float | None] = mapped_column(Float)
    render_checks: Mapped[list | None] = mapped_column(JSON)  # quality checks of the final render
    # Clip Factory: the variant this edit makes, its subtitle style and hook line.
    variant_id: Mapped[str | None] = mapped_column(String(40), index=True)
    subtitle_style: Mapped[str | None] = mapped_column(String(40))
    hook_text: Mapped[str | None] = mapped_column(Text)
    broll: Mapped[bool | None] = mapped_column(Boolean)  # plan B-roll with the AI draft
    # B-roll moments: [{id, start, end, text, query, prompt, style, label, candidates}]
    moments: Mapped[list | None] = mapped_column(JSON)
    attempts: Mapped[int] = mapped_column(Integer)
    lease_owner: Mapped[str | None] = mapped_column(String(40))
    lease_until: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class EditVersionRecord(Base):
    """Every saved EDL, kept: the creator can see and restore earlier versions."""

    __tablename__ = "edit_versions"
    __table_args__ = (UniqueConstraint("edit_id", "version"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    edit_id: Mapped[str] = mapped_column(ForeignKey("edits.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    author: Mapped[str] = mapped_column(String(10))  # rules | ai | user
    edl: Mapped[dict] = mapped_column(JSON)
    edl_hash: Mapped[str] = mapped_column(String(64))
    fixes: Mapped[list] = mapped_column(JSON)  # what the validator changed
    model: Mapped[str | None] = mapped_column(String(80))
    cost_usd: Mapped[float] = mapped_column(Float)
    created_at: Mapped[int] = mapped_column(BigInteger)


class EditAssetRecord(Base):
    """A B-roll or product visual a creator's edits can use, with where it came from.

    Every asset records its licence and attribution: the validator rejects overlays of
    an asset without a licence. Files are stored once per creator by SHA-256
    (MEDIA_DIR/smartedit-assets/), with a small JPEG thumbnail for the editor.

    source: campaign (uploaded for a campaign) | pexels | pixabay | flux | hf | card
    kind:   campaign | stock | ai  (what campaign rules can ban)
    media:  image | video
    """

    __tablename__ = "edit_assets"
    __table_args__ = (UniqueConstraint("user_id", "sha256"),)
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    campaign_id: Mapped[str | None] = mapped_column(String(40), index=True)
    sha256: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(20))
    kind: Mapped[str] = mapped_column(String(10))
    media: Mapped[str] = mapped_column(String(10))
    stored_name: Mapped[str] = mapped_column(String(100))
    thumb_name: Mapped[str | None] = mapped_column(String(100))
    content_type: Mapped[str] = mapped_column(String(60))
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    duration: Mapped[float | None] = mapped_column(Float)
    label: Mapped[str | None] = mapped_column(String(200))  # e.g. the product's name
    query: Mapped[str | None] = mapped_column(Text)  # stock search or image prompt
    source_id: Mapped[str | None] = mapped_column(String(100))
    page_url: Mapped[str | None] = mapped_column(Text)
    author: Mapped[str | None] = mapped_column(String(200))
    author_url: Mapped[str | None] = mapped_column(Text)
    licence: Mapped[str] = mapped_column(String(200))
    licence_url: Mapped[str | None] = mapped_column(Text)
    attribution: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger)


class EditUsageRecord(Base):
    """One stock API request or one AI image, for the daily caps (UTC day)."""

    __tablename__ = "edit_usage"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    day: Mapped[str] = mapped_column(String(10), index=True)
    kind: Mapped[str] = mapped_column(String(10))  # stock | image
    cost_usd: Mapped[float] = mapped_column(Float)
    created_at: Mapped[int] = mapped_column(BigInteger)
