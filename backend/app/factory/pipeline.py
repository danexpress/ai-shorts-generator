"""Factory steps run by the workers: mining a transcribed source, and approving moments.

Mining replaces the normal highlight pass for footage imported by a watched folder: the
cheap model finds many candidates, the strong one rescores the best, and the results are
stored both as moments (with scores and reasons) and as the project's suggestions, so the
usual editor and Clipper Mode screens work on them too.
"""

import logging
import time

from sqlalchemy import select

from ..ai_usage import record_tokens
from ..campaigns.db_models import CampaignRecord, CampaignSourceRecord
from ..campaigns.gate import campaign_view
from ..db_models import ProjectRecord, TranscriptRecord
from ..llm import LLMUnavailable
from ..llm_openai import build_llm
from ..ops import alert
from ..store import oid
from .costs import record_cost
from .db_models import MomentRecord, SourceFileRecord, VariantRecord
from .learning import deprioritised, learned_for
from .mining import PROMPT_VERSION, MiningFailed, bounds_for, mine
from .variants import plan_variants

logger = logging.getLogger(__name__)


def is_factory_project(db, project_id) -> bool:
    return (
        db.scalar(select(SourceFileRecord.id).where(SourceFileRecord.project_id == project_id))
        is not None
    )


def mining_models(settings):
    cheap = build_llm(settings, settings.mining_model, "low", "default", "Mining", 16000)
    strong = build_llm(
        settings, settings.mining_escalation_model, "medium", "default", "Mining rescoring", 16000
    )
    return cheap, strong


def mine_job(worker, job_id) -> None:
    """The analyzing stage for a factory source (called by the processing worker)."""
    started = time.monotonic()
    with worker.database.transaction() as db:
        job = worker.owned_job(db, job_id, "analyzing")
        project = db.get(ProjectRecord, job.projectId)
        segments = db.get(TranscriptRecord, project.id).segments
        duration, user_id, project_id = project.durationSec, project.userId, project.id
        source = db.get(CampaignSourceRecord, project_id)
        campaign_id = source.campaign_id if source else ""
        campaign = campaign_view(db, db.get(CampaignRecord, campaign_id)) if campaign_id else None
        # What this creator's results say works, and whether this campaign earns enough.
        learned = learned_for(db, user_id, worker.now())
        slow = campaign_id in deprioritised(db, user_id, worker.now())
    cheap, strong = worker.mining_models()
    try:
        moments = mine(
            segments,
            duration,
            campaign,
            worker.settings,
            cheap,
            strong,
            worker.settings.factory_variants,
            learned,
        )
    except (MiningFailed, LLMUnavailable) as exc:
        logger.warning("Moment mining failed for job %s: %s", job_id, exc)
        alert(
            "Factory mining failed",
            "error",
            job=job_id,
            project=project_id,
            error=type(exc).__name__,
        )
        return worker.fail(job_id, "analyzing", "ANALYSIS_FAILED")
    finally:
        record_mining_cost(worker, user_id, project_id, cheap, strong)
    if not moments:
        return worker.fail(job_id, "analyzing", "NO_HIGHLIGHTS")
    now = worker.now()
    with worker.database.transaction() as db:
        job = worker.owned_job(db, job_id, "analyzing")
        project = db.get(ProjectRecord, job.projectId)
        store = worker.store(db)
        clips = []
        for m in moments:
            m["clip_id"] = oid("clp")
            clips.append(
                {
                    "id": m["clip_id"],
                    "start": m["start"],
                    "end": m["end"],
                    "duration": round(m["end"] - m["start"], 1),
                    "hook": m["hook"],
                    "scores": None,
                    "combined": round(m["score"] * 10),
                    "reason": m["reason"],
                    "tags": [],
                }
            )
        store.save_run(
            project, dict(job.params), clips, PROMPT_VERSION, worker.settings.mining_model
        )
        top = worker.settings.factory_render_top
        if slow:  # below the creator's earnings-per-hour threshold: render fewer
            top = max(1, top // 2)
        for rank, m in enumerate(moments, 1):
            record = MomentRecord(
                id=oid("mom"),
                user_id=user_id,
                campaign_id=campaign_id,
                project_id=project_id,
                clip_id=m["clip_id"],
                start=m["start"],
                end=m["end"],
                hook=m["hook"],
                hooks=m["hooks"],
                scores=m["scores"],
                score=m["score"],
                reason=m["reason"],
                tier=m["tier"],
                rank=rank,
                status="candidate",
                created_at=now,
            )
            db.add(record)
            if rank <= top and campaign is not None:
                approve(db, worker.settings, record, segments, campaign, now, learned)
        store.stage_done(job, project, now)
    logger.info(
        "Job %s mined %d moment(s) in %.1fs", job_id, len(moments), time.monotonic() - started
    )


def record_mining_cost(worker, user_id, project_id, *models):
    try:
        with worker.database.transaction() as db:
            for model in models:
                usage = getattr(model, "usage", None)
                if usage is None or not getattr(usage, "calls", 0):
                    continue
                record_tokens(db, user_id, "mining", usage, worker.now())
                record_cost(db, user_id, "mining", "ai", usage.cost or 0, worker.now(), project_id)
    except Exception:  # accounting never fails the job
        logger.exception("Could not record mining cost for %s", project_id)


def approve(
    db, settings, moment: MomentRecord, segments, campaign: dict, now, learned=None
) -> list:
    """Approve a moment for rendering: plan its variants (caption styles that have
    earned views first) and queue them."""
    if moment.status == "approved":
        return []
    low, high = bounds_for(campaign)
    moment.status = "approved"
    variants = []
    if learned is None:
        learned = learned_for(db, moment.user_id, now)
    presets = learned.preset_order()
    for plan in plan_variants(moment, segments, low, high, settings.factory_variants, presets):
        variant = VariantRecord(
            id=oid("var"),
            moment_id=moment.id,
            user_id=moment.user_id,
            campaign_id=moment.campaign_id,
            project_id=moment.project_id,
            status="queued",
            attempts=0,
            created_at=now,
            updated_at=now,
            **plan,
        )
        db.add(variant)
        if campaign.get("smart_edit"):
            from ..smartedit.factory import create_for_variant

            create_for_variant(db, variant, now)  # the variant waits in "editing"
        variants.append(variant)
    return variants
