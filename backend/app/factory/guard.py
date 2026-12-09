"""Cost guard and circuit breakers for the overnight factory.

- Daily caps per creator (UTC day): mining AI spend and render compute spend (Hugging
  Face Jobs GPU/CPU). When today's spend reaches a cap the breaker opens: no new footage
  is started (AI) or no paid render is claimed (GPU) until the next UTC day or until the
  creator raises the cap. Work already running finishes, so a cap can be passed by at
  most one source's mining or the renders in flight.
- Failure breaker: FAILURE_LIMIT render failures in a row pause all renders for
  PAUSE_MINUTES (something systemic: FFmpeg missing, the GPU provider down), with an
  alert. The creator can resume early.
Every trip is recorded once per day as an ops event and alerted.
"""

from sqlalchemy import func, select

from ..ops import alert
from ..store import oid
from .costs import day_of
from .db_models import CostRecord, FactoryPreferencesRecord, OpsEventRecord

FAILURE_LIMIT = 5
PAUSE_MINUTES = 30
KINDS = ("ai", "gpu")


def caps(db, settings, user_id) -> dict[str, float]:
    prefs = db.get(FactoryPreferencesRecord, user_id)
    ai = prefs.daily_ai_cap_usd if prefs and prefs.daily_ai_cap_usd is not None else None
    gpu = prefs.daily_gpu_cap_usd if prefs and prefs.daily_gpu_cap_usd is not None else None
    return {
        "ai": settings.factory_daily_ai_usd if ai is None else ai,
        "gpu": settings.factory_daily_gpu_usd if gpu is None else gpu,
    }


def spent(db, user_id, now, which) -> float:
    kind = CostRecord.kind == "ai" if which == "ai" else CostRecord.kind != "ai"
    return float(
        db.scalar(
            select(func.coalesce(func.sum(CostRecord.amount_usd), 0.0)).where(
                CostRecord.user_id == user_id, CostRecord.day == day_of(now), kind
            )
        )
    )


def record_event(db, user_id, kind, message, now, until=None, **tags) -> bool:
    """Record (and alert) an event once per user, kind and day; True when new."""
    exists = db.scalar(
        select(OpsEventRecord.id).where(
            OpsEventRecord.kind == kind,
            OpsEventRecord.day == day_of(now),
            OpsEventRecord.resolved_at.is_(None),
            OpsEventRecord.user_id.is_(None)
            if user_id is None
            else OpsEventRecord.user_id == user_id,
        )
    )
    if exists:
        return False
    db.add(
        OpsEventRecord(
            id=oid("ops"),
            user_id=user_id,
            kind=kind,
            day=day_of(now),
            message=message[:500],
            until=until,
            created_at=now,
        )
    )
    alert(message, "warning", kind=kind, user=user_id or "-", **tags)
    return True


def budget_open(db, settings, user_id, now, which) -> bool:
    """True (and the trip recorded) when today's spend has reached the cap."""
    cap = caps(db, settings, user_id)[which]
    used = spent(db, user_id, now, which)
    if used < cap:
        return False
    label = "AI" if which == "ai" else "GPU"
    record_event(
        db,
        user_id,
        f"budget_{which}",
        f"Daily {label} budget reached: factory {'mining' if which == 'ai' else 'paid renders'} "
        "paused until tomorrow (UTC)",
        now,
    )
    return True


def renders_paused(db, now) -> int | None:
    """When paused after repeated failures: the time renders resume."""
    return db.scalar(
        select(func.max(OpsEventRecord.until)).where(
            OpsEventRecord.kind == "renders_paused",
            OpsEventRecord.resolved_at.is_(None),
            OpsEventRecord.until > now,
        )
    )


def pause_renders(db, now, last_error: str) -> None:
    for event in db.scalars(
        select(OpsEventRecord).where(
            OpsEventRecord.kind == "renders_paused", OpsEventRecord.resolved_at.is_(None)
        )
    ):
        event.resolved_at = now  # a new pause replaces an expired one
    db.add(
        OpsEventRecord(
            id=oid("ops"),
            user_id=None,
            kind="renders_paused",
            day=day_of(now),
            message=f"{FAILURE_LIMIT} renders failed in a row; renders paused for "
            f"{PAUSE_MINUTES} minutes. Last error: {last_error}"[:500],
            until=now + PAUSE_MINUTES * 60_000,
            created_at=now,
        )
    )
    alert("Factory renders paused after repeated failures", "error", error=last_error[:120])


def resume_renders(db, now) -> int:
    resumed = 0
    for event in db.scalars(
        select(OpsEventRecord).where(
            OpsEventRecord.kind == "renders_paused", OpsEventRecord.resolved_at.is_(None)
        )
    ):
        event.resolved_at, resumed = now, resumed + 1
    return resumed


def status(db, settings, user_id, now) -> dict:
    limits = caps(db, settings, user_id)
    result = {}
    for which in KINDS:
        used = round(spent(db, user_id, now, which), 4)
        result[which] = {"spent_usd": used, "cap_usd": limits[which], "open": used >= limits[which]}
    result["renders_paused_until"] = renders_paused(db, now)
    from ..smartedit import budget as smartedit_budget

    result["smart_edit"] = smartedit_budget.status(db, settings, user_id, now)
    return result
