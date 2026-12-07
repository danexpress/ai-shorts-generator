"""Factory spending: one row per charge, summed per day for budgets and the dashboard."""

from datetime import UTC, datetime

from sqlalchemy import func, select

from ..store import oid
from .db_models import CostRecord


def day_of(now_ms: int) -> str:
    return datetime.fromtimestamp(now_ms / 1000, UTC).date().isoformat()


def record_cost(db, user_id, stage, kind, amount, now_ms, ref_id=None) -> None:
    if not amount:
        return
    db.add(
        CostRecord(
            id=oid("cost"),
            user_id=user_id,
            day=day_of(now_ms),
            stage=stage,
            kind=kind,
            amount_usd=round(float(amount), 6),
            ref_id=ref_id,
            created_at=now_ms,
        )
    )


def spent_today(db, user_id, now_ms, kind=None) -> float:
    query = select(func.coalesce(func.sum(CostRecord.amount_usd), 0.0)).where(
        CostRecord.user_id == user_id, CostRecord.day == day_of(now_ms)
    )
    if kind:
        query = query.where(CostRecord.kind == kind)
    return float(db.scalar(query))
