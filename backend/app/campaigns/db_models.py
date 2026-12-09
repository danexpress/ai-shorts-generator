"""Campaign tables (additive)."""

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


class CampaignRecord(Base):
    """A paid clipping campaign and the brief's rules, as the creator confirmed them."""

    __tablename__ = "campaigns"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    # content_rewards | vyro | clipping_net | other
    platform: Mapped[str] = mapped_column(String(30))
    url: Mapped[str | None] = mapped_column(Text)
    cpm: Mapped[float | None] = mapped_column(Float)  # payout per 1,000 views
    max_payout_per_clip: Mapped[float | None] = mapped_column(Float)
    min_views: Mapped[int | None] = mapped_column(Integer)
    allowed_platforms: Mapped[list] = mapped_column(JSON)  # youtube | tiktok | x | instagram
    required_text: Mapped[list] = mapped_column(JSON)
    required_hashtags: Mapped[list] = mapped_column(JSON)
    required_mentions: Mapped[list] = mapped_column(JSON)
    required_links: Mapped[list] = mapped_column(JSON)
    disclosure_text: Mapped[str | None] = mapped_column(Text)
    # none | caption | on_screen | both
    disclosure_placement: Mapped[str] = mapped_column(String(20))
    disclosure_seconds: Mapped[float] = mapped_column(Float)
    banned_styles: Mapped[str | None] = mapped_column(Text)
    min_seconds: Mapped[float | None] = mapped_column(Float)
    max_seconds: Mapped[float | None] = mapped_column(Float)
    pre_approval: Mapped[bool] = mapped_column(Boolean)
    repost_limit: Mapped[int] = mapped_column(Integer)  # posts of one clip per account
    status: Mapped[str] = mapped_column(String(20))  # draft | active | paused | ended
    notes: Mapped[str | None] = mapped_column(Text)
    brief: Mapped[str | None] = mapped_column(Text)  # the pasted brief, kept for reference
    # Remaining campaign budget the creator enters by hand, and when to warn about it.
    budget_remaining_usd: Mapped[float | None] = mapped_column(Float)
    budget_alert_below_usd: Mapped[float | None] = mapped_column(Float)
    budget_updated_at: Mapped[int | None] = mapped_column(BigInteger)
    # Smart Edit: what the brief allows. True unless the brief bans it.
    allow_broll: Mapped[bool] = mapped_column(Boolean, default=True)
    allow_stock: Mapped[bool] = mapped_column(Boolean, default=True)
    allow_ai_images: Mapped[bool] = mapped_column(Boolean, default=True)
    allow_edits: Mapped[bool] = mapped_column(Boolean, default=True)
    allow_music: Mapped[bool] = mapped_column(Boolean, default=True)
    # Clip Factory: make this campaign's variants with Smart Edit (off by default).
    smart_edit: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger)


class CampaignSourceRecord(Base):
    """A local upload (project) supplied as this campaign's footage. A source belongs to
    one campaign, so clips cut from it are checked against that campaign's brief."""

    __tablename__ = "campaign_sources"
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    campaign_id: Mapped[str] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    added_at: Mapped[int] = mapped_column(BigInteger)


class CampaignAccountRecord(Base):
    """An account that posts for a campaign: a connected account (API posting) or just
    a handle the creator posts from by hand (manual posting)."""

    __tablename__ = "campaign_accounts"
    __table_args__ = (
        UniqueConstraint("campaign_id", "platform", "handle", name="uq_campaign_account"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    campaign_id: Mapped[str] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    platform: Mapped[str] = mapped_column(String(16))
    social_account_id: Mapped[str | None] = mapped_column(
        ForeignKey("social_accounts.id", ondelete="SET NULL"), index=True
    )
    handle: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[int] = mapped_column(BigInteger)


class ClipFingerprintRecord(Base):
    """What a render shows: its source range and one perceptual hash per second.

    Kept after the render file expires, so a clip can't be reposted from a re-render."""

    __tablename__ = "clip_fingerprints"
    render_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    project_id: Mapped[str] = mapped_column(String(40), index=True)
    source_start: Mapped[float] = mapped_column(Float)
    source_end: Mapped[float] = mapped_column(Float)
    # Smart Edits keep several stretches: [[start, end], …]. None: just start–end.
    source_ranges: Mapped[list | None] = mapped_column(JSON)
    hashes: Mapped[list] = mapped_column(JSON)  # 64-bit dHash per second, as hex
    created_at: Mapped[int] = mapped_column(BigInteger)


class CampaignPostRecord(Base):
    """A clip posted for a campaign, through the API (a publish job) or by hand (a live
    URL the creator pasted). Counts toward duplicate and repost rules."""

    __tablename__ = "campaign_posts"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    campaign_id: Mapped[str] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), index=True
    )
    campaign_account_id: Mapped[str | None] = mapped_column(
        ForeignKey("campaign_accounts.id", ondelete="SET NULL"), index=True
    )
    platform: Mapped[str] = mapped_column(String(16))
    render_id: Mapped[str] = mapped_column(String(40), index=True)
    method: Mapped[str] = mapped_column(String(10))  # api | manual
    publish_job_id: Mapped[str | None] = mapped_column(String(40), index=True)
    live_url: Mapped[str | None] = mapped_column(Text)
    caption: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[int] = mapped_column(BigInteger, index=True)
