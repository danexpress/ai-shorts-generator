"""Smart Edit tables (additive)."""

from sqlalchemy import JSON, BigInteger, Float, ForeignKey, Integer, String, Text, UniqueConstraint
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
