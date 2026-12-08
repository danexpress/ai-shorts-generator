"""Monthly AI allowance (actions) and per-user token accounting.

An *action* is a creator request that runs paid AI work beyond the video minutes they
already pay for: regenerating moments, writing or rewriting a Story script, and Story
scene/full previews. Each counts once, when it is requested. Separately, every model
call's token usage is recorded (from the API response) for cost visibility.
"""

from datetime import UTC, datetime

from sqlalchemy import func, select

from .db_models import AiUsageRecord, UserRecord
from .errors import ApiError

ACTION_KINDS = ("regenerate_moments", "story_script", "story_preview", "smart_edit_draft")


def oid() -> str:
    from .store import oid as make

    return make("aiu")


def month_start(now_ms: int) -> int:
    current = datetime.fromtimestamp(now_ms / 1000, UTC)
    first = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return int(first.timestamp() * 1000)


def monthly_limit(user: UserRecord, settings) -> int | None:
    if user.unlimitedUsage:
        return None
    return user.aiLimitMonthly if user.aiLimitMonthly is not None else settings.ai_monthly_actions


def used_actions(db, user_id: str, now_ms: int) -> int:
    return db.scalar(
        select(func.count(AiUsageRecord.id)).where(
            AiUsageRecord.userId == user_id,
            AiUsageRecord.counted.is_(True),
            AiUsageRecord.createdAt >= month_start(now_ms),
        )
    )


def charge_action(db, settings, user_id: str, kind: str, now_ms: int) -> None:
    """Count one AI action, or raise 402 when this month's allowance is used up.

    Runs in the request's transaction, so a request that fails afterwards is not charged.
    """
    user = db.get(UserRecord, user_id)
    limit = monthly_limit(user, settings) if user else 0
    if limit is not None and used_actions(db, user_id, now_ms) >= limit:
        raise ApiError(
            "AI_LIMIT_REACHED",
            f"You've used this month's {limit} AI actions. They reset on the 1st (UTC).",
            402,
        )
    db.add(
        AiUsageRecord(
            id=oid(),
            userId=user_id,
            kind=kind,
            counted=True,
            model=None,
            inputTokens=0,
            outputTokens=0,
            cacheReadTokens=0,
            costUsd=None,
            createdAt=now_ms,
        )
    )


def record_tokens(db, user_id: str, kind: str, usage, now_ms: int) -> None:
    """Store the tokens an LLM wrapper's `Usage` accumulated (nothing if no call ran)."""
    if usage is None or not getattr(usage, "calls", 0):
        return
    db.add(
        AiUsageRecord(
            id=oid(),
            userId=user_id,
            kind=kind,
            counted=False,
            model=",".join(sorted(usage.models))[:200] or None,
            inputTokens=usage.input_tokens + usage.cache_write_tokens,
            outputTokens=usage.output_tokens,
            cacheReadTokens=usage.cache_read_tokens,
            costUsd=None if usage.cost is None else round(usage.cost, 6),
            createdAt=now_ms,
        )
    )


def summary(db, settings, user: UserRecord, now_ms: int) -> dict:
    start = month_start(now_ms)
    used = used_actions(db, user.id, now_ms)
    limit = monthly_limit(user, settings)
    tokens_in, tokens_out = db.execute(
        select(
            func.coalesce(func.sum(AiUsageRecord.inputTokens + AiUsageRecord.cacheReadTokens), 0),
            func.coalesce(func.sum(AiUsageRecord.outputTokens), 0),
        ).where(AiUsageRecord.userId == user.id, AiUsageRecord.createdAt >= start)
    ).one()
    return {
        "usedActions": used,
        "limitActions": limit,
        "remainingActions": None if limit is None else max(0, limit - used),
        "inputTokens": int(tokens_in),
        "outputTokens": int(tokens_out),
    }
