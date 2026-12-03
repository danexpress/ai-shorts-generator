"""Campaign tables (additive)."""

from sqlalchemy import JSON, BigInteger, Boolean, Float, ForeignKey, Integer, String, Text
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
