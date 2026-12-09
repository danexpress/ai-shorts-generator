"""Daily caps for Smart Edit's paid or rate-limited extras, per creator (UTC day).

- stock: requests to the Pexels and Pixabay APIs (`SMARTEDIT_DAILY_STOCK_CALLS`). Cached
  searches don't count; they cost no request.
- image: AI images generated (`SMARTEDIT_DAILY_IMAGES`), and what they cost
  (`SMARTEDIT_DAILY_IMAGE_USD`; local FLUX is free, hosted providers aren't).

At a cap the source is skipped for the rest of the day (B-roll falls back to the next
source, or the moment gets none), and an ops alert is raised once per day.
"""

import uuid

from sqlalchemy import func, select

from ..factory.costs import day_of
from .db_models import EditUsageRecord


def used(db, user_id: str, now: int, kind: str) -> tuple[int, float]:
    count, usd = db.execute(
        select(
            func.count(EditUsageRecord.id), func.coalesce(func.sum(EditUsageRecord.cost_usd), 0.0)
        ).where(
            EditUsageRecord.user_id == user_id,
            EditUsageRecord.day == day_of(now),
            EditUsageRecord.kind == kind,
        )
    ).one()
    return int(count), float(usd)


def caps(settings) -> dict:
    return {
        "stock": settings.smartedit_daily_stock_calls,
        "images": settings.smartedit_daily_images,
        "image_usd": settings.smartedit_daily_image_usd,
    }


def take(db, settings, user_id: str, now: int, kind: str, cost: float = 0.0) -> str | None:
    """Count one stock request or one image. When a cap is reached, returns why instead
    (and records the once-a-day alert, which the caller's transaction commits)."""
    from ..factory.guard import record_event

    count, usd = used(db, user_id, now, kind)
    limit = caps(settings)
    if kind == "stock":
        over = count >= limit["stock"]
    else:
        over = count >= limit["images"] or usd + cost > limit["image_usd"] + 1e-9
    if over:
        what = "stock API requests" if kind == "stock" else "AI B-roll images"
        message = f"Daily Smart Edit cap for {what} reached until tomorrow (UTC)"
        record_event(db, user_id, f"budget_{kind}", message, now)
        return f"today's cap for {what} is reached"
    db.add(
        EditUsageRecord(
            id="edu_" + uuid.uuid4().hex[:24],
            user_id=user_id,
            day=day_of(now),
            kind=kind,
            cost_usd=round(cost, 6),
            created_at=now,
        )
    )
    return None


def status(db, settings, user_id: str, now: int) -> dict:
    stock, _ = used(db, user_id, now, "stock")
    images, usd = used(db, user_id, now, "image")
    limit = caps(settings)
    return {
        "stock_calls": stock,
        "stock_cap": limit["stock"],
        "images": images,
        "images_cap": limit["images"],
        "image_usd": round(usd, 4),
        "image_usd_cap": limit["image_usd"],
    }
