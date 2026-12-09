"""Saving a finished render: the record, its fingerprint and its file name.

Shared by the render route and the Clip Factory so every render is fingerprinted the
same way (duplicate and repost rules depend on it).
"""

import re
from pathlib import Path

from .campaigns.db_models import ClipFingerprintRecord
from .campaigns.fingerprint import frame_hashes
from .db_models import RenderRecord
from .renderer import ffmpeg_path


def render_filename(project_name: str, hook: str, resolution: int, suffix: str = "") -> str:
    base = re.sub(r"[^a-zA-Z0-9_-]+", "-", project_name).strip("-").lower() or "short"
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", hook).strip("-").lower()[:48].strip("-")
    return f"{base}-{slug or 'short'}{suffix}-{resolution}p.mp4"


def record_render(
    db,
    settings,
    *,
    render_id: str,
    project,
    user_id: str,
    clip: dict,
    destination: Path,
    resolution: int,
    framing: str,
    captions: dict | None,
    disclosure: dict | None,
    now: int,
    filename_suffix: str = "",
    source_ranges: list | None = None,
    edit_id: str | None = None,
    edit_version: int | None = None,
) -> RenderRecord:
    record = RenderRecord(
        id=render_id,
        projectId=project.id,
        userId=user_id,
        clipId=clip["id"],
        storedName=destination.name,
        fileName=render_filename(project.name, clip.get("hook") or "", resolution, filename_suffix),
        resolution=resolution,
        durationSec=clip["duration"],
        sizeBytes=destination.stat().st_size,
        createdAt=now,
        expiresAt=now + settings.render_retention_days * 86_400_000,
        framing=framing,
        captions=captions,
        disclosure=disclosure,
        editId=edit_id,
        editVersion=edit_version,
    )
    db.add(record)
    # Fingerprint every render (source range + per-second perceptual hashes), so a clip
    # can't be posted to two campaigns or reposted beyond a brief's limit.
    db.add(
        ClipFingerprintRecord(
            render_id=render_id,
            user_id=user_id,
            project_id=project.id,
            source_start=clip["start"],
            source_end=clip["end"],
            source_ranges=source_ranges,
            hashes=frame_hashes(destination, ffmpeg_path(settings.ffmpeg_binary)),
            created_at=now,
        )
    )
    db.flush()
    return record
