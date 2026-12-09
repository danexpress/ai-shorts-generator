"""Smart Edit as a Clip Factory stage: after moment mining, before Auto-QA.

For a campaign with `smart_edit` on, each approved moment's variants get a Smart Edit
instead of a plain crop. The variants differ in more than the hook line: cut pacing,
shot length, whether B-roll is added, and subtitle style. A variant waits in "editing"
until its edit is drafted (word timing, faces, AI draft, shots, B-roll), then the render
pool renders that EDL (final quality, locally), and Auto-QA checks it as usual.

The AI draft counts against the factory's daily AI budget (like mining), not the
creator's monthly AI actions; once that budget is spent, drafts fall back to rules.
"""

import uuid

from .db_models import EditRecord

# One look per variant number (cycled): pacing, shot length, B-roll, subtitle style.
VARIATIONS = (
    {"aggressiveness": "medium", "shot_seconds": None, "broll": True, "style": "bold-karaoke"},
    {"aggressiveness": "high", "shot_seconds": 2.0, "broll": True, "style": "two-tone"},
    {"aggressiveness": "light", "shot_seconds": 3.0, "broll": False, "style": "boxed"},
    {"aggressiveness": "medium", "shot_seconds": 2.5, "broll": True, "style": "outline-pop"},
)


def variation(number: int) -> dict:
    return VARIATIONS[(number - 1) % len(VARIATIONS)]


def create_for_variant(db, variant, now: int, ai: bool = True) -> EditRecord:
    """Queue the Smart Edit that will produce `variant` (which waits in "editing")."""
    look = variation(variant.number)
    edit = EditRecord(
        id="sme_" + uuid.uuid4().hex[:24],
        user_id=variant.user_id,
        project_id=variant.project_id,
        clip_id=variant.id,
        clip_start=variant.start,
        clip_end=variant.end,
        aggressiveness=look["aggressiveness"],
        platform="any",
        draft_mode="ai" if ai else "rules",
        split_screen=True,
        shot_seconds=look["shot_seconds"],
        broll=look["broll"],
        variant_id=variant.id,
        subtitle_style=look["style"],
        hook_text=variant.hook_text,
        status="queued",
        version=0,
        attempts=0,
        created_at=now,
        updated_at=now,
    )
    db.add(edit)
    variant.status = "editing"
    return edit


def edit_for_variant(db, variant_id: str) -> EditRecord | None:
    from sqlalchemy import select

    return db.scalar(select(EditRecord).where(EditRecord.variant_id == variant_id))


def variant_ready(db, edit: EditRecord, ok: bool, error: str | None, now: int) -> None:
    """Move the edit's variant on: queued for rendering, or failed with the reason."""
    if not edit.variant_id:
        return
    from ..factory.db_models import VariantRecord

    variant = db.get(VariantRecord, edit.variant_id)
    if variant is None or variant.status != "editing":
        return
    variant.status = "queued" if ok else "failed"
    variant.error = None if ok else (error or "Smart Edit couldn't prepare this variant.")
    variant.updated_at = now
