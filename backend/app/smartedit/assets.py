"""Stored B-roll and product assets: validation, thumbnails and signed thumbnail links.

Files live in MEDIA_DIR/smartedit-assets/ named by SHA-256, so the same file is stored
once per creator however often it's found or uploaded. Images are checked by decoding
them (Pillow), videos with FFmpeg; anything else is refused.
"""

import hashlib
import hmac
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from sqlalchemy import select

from ..errors import ApiError
from .db_models import EditAssetRecord

IMAGE_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
VIDEO_TYPES = {"video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm"}
MAX_BYTES = 200 * 1024 * 1024
MAX_VIDEO_SECONDS = 120
THUMB_SIZE = 320
LINK_SECONDS = 1800
DURATION = re.compile(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)")
SIZE = re.compile(r"Video: .*?(\d{2,5})x(\d{2,5})")


def asset_dir(settings) -> Path:
    return (settings.media_dir / "smartedit-assets").resolve()


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def probe_image(path: Path) -> tuple[int, int]:
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(path) as image:
            image.verify()
        with Image.open(path) as image:
            return image.size
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ApiError("INVALID_INPUT", "That file isn't a readable image.", 422) from exc


def probe_video(path: Path, ffmpeg: str) -> tuple[int, int, float]:
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    size, duration = SIZE.search(result.stderr), DURATION.search(result.stderr)
    if not size or not duration:
        raise ApiError("INVALID_INPUT", "That file isn't a readable video.", 422)
    hours, minutes, seconds = duration.groups()
    total = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    if total > MAX_VIDEO_SECONDS:
        raise ApiError(
            "INVALID_INPUT", f"B-roll videos can be at most {MAX_VIDEO_SECONDS} seconds.", 422
        )
    return int(size.group(1)), int(size.group(2)), round(total, 3)


def make_thumbnail(path: Path, media: str, destination: Path, ffmpeg: str) -> bool:
    from PIL import Image

    try:
        if media == "video":
            frame = destination.with_suffix(".frame.jpg")
            subprocess.run(
                [
                    ffmpeg,
                    "-v",
                    "error",
                    "-y",
                    "-ss",
                    "0.5",
                    "-i",
                    str(path),
                    "-frames:v",
                    "1",
                    str(frame),
                ],
                capture_output=True,
                timeout=60,
                check=False,
            )
            source = frame
        else:
            source = path
        with Image.open(source) as image:
            image = image.convert("RGB")
            image.thumbnail((THUMB_SIZE, THUMB_SIZE))
            image.save(destination, "JPEG", quality=80)
        if media == "video":
            source.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def store(
    db,
    settings,
    *,
    user_id: str,
    path: Path,
    content_type: str,
    source: str,
    kind: str,
    licence: str,
    now: int,
    ffmpeg: str,
    **meta,
) -> EditAssetRecord:
    """Validate and keep `path` (moved into the asset folder); returns the asset row.
    The same file already stored for this creator is returned as is."""
    if not licence:
        raise ApiError("INVALID_INPUT", "Every asset needs a recorded licence.", 422)
    if content_type in IMAGE_TYPES:
        media, extension = "image", IMAGE_TYPES[content_type]
    elif content_type in VIDEO_TYPES:
        media, extension = "video", VIDEO_TYPES[content_type]
    else:
        raise ApiError(
            "INVALID_INPUT", "Use a JPEG, PNG or WebP image, or an MP4, MOV or WebM video.", 415
        )
    if path.stat().st_size > MAX_BYTES:
        raise ApiError("INVALID_INPUT", "Assets can be at most 200 MB.", 413)
    digest = sha256_of(path)
    existing = db.scalar(
        select(EditAssetRecord).where(
            EditAssetRecord.user_id == user_id, EditAssetRecord.sha256 == digest
        )
    )
    if existing is not None:
        path.unlink(missing_ok=True)
        if meta.get("campaign_id") and not existing.campaign_id:
            existing.campaign_id = meta["campaign_id"]
        if meta.get("label") and not existing.label:
            existing.label = meta["label"]
        return existing
    if media == "image":
        width, height = probe_image(path)
        duration = None
    else:
        width, height, duration = probe_video(path, ffmpeg)
    root = asset_dir(settings)
    root.mkdir(parents=True, exist_ok=True)
    stored = f"{digest}{extension}"
    shutil.move(str(path), root / stored)
    thumb = f"{digest}.thumb.jpg"
    has_thumb = make_thumbnail(root / stored, media, root / thumb, ffmpeg)
    record = EditAssetRecord(
        id="ast_" + uuid.uuid4().hex[:24],
        user_id=user_id,
        sha256=digest,
        source=source,
        kind=kind,
        media=media,
        stored_name=stored,
        thumb_name=thumb if has_thumb else None,
        content_type=content_type,
        width=width,
        height=height,
        duration=duration,
        licence=licence,
        created_at=now,
        **meta,
    )
    db.add(record)
    db.flush()
    return record


def file_of(settings, record: EditAssetRecord) -> Path | None:
    root = asset_dir(settings)
    path = (root / record.stored_name).resolve()
    return path if path.parent == root and path.is_file() else None


def context_assets(db, user_id: str) -> dict[str, dict]:
    """asset id -> {kind, licence, campaign_id} for validating a creator's EDLs."""
    return {
        a.id: {"kind": a.kind, "licence": a.licence, "campaign_id": a.campaign_id}
        for a in db.scalars(select(EditAssetRecord).where(EditAssetRecord.user_id == user_id))
    }


def signature(asset_id: str, expires: int, key: str) -> str:
    message = f"smart-edit-asset:{asset_id}:{expires}".encode()
    return hmac.new(key.encode(), message, hashlib.sha256).hexdigest()


def thumb_url(settings, asset_id: str, now_s: float) -> str:
    expires = int(now_s) + LINK_SECONDS
    sig = signature(asset_id, expires, settings.media_signing_key)
    return f"/v1/smart-edit-assets/{asset_id}/thumb?expires={expires}&signature={sig}"


def public(settings, record: EditAssetRecord, now_s: float) -> dict:
    return {
        "id": record.id,
        "campaignId": record.campaign_id,
        "source": record.source,
        "kind": record.kind,
        "media": record.media,
        "width": record.width,
        "height": record.height,
        "duration": record.duration,
        "label": record.label,
        "query": record.query,
        "pageUrl": record.page_url,
        "author": record.author,
        "authorUrl": record.author_url,
        "licence": record.licence,
        "licenceUrl": record.licence_url,
        "attribution": record.attribution,
        "thumbUrl": thumb_url(settings, record.id, now_s) if record.thumb_name else None,
        "createdAt": record.created_at,
    }


def delete_asset(db, settings, record: EditAssetRecord) -> None:
    root = asset_dir(settings)
    for name in (record.stored_name, record.thumb_name):
        if name:
            path = (root / name).resolve()
            if path.parent == root:
                path.unlink(missing_ok=True)
    db.delete(record)
