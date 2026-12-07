"""Clip Factory: watched folders, mined moments and their variants."""

from fastapi import APIRouter, Request

from ..factory.dashboard import CapsBody, OpsView
from ..factory.learning import PreferencesBody, ReportView, TimerStart, TimerView, ViewsEntry
from ..factory.metrics import ViewsResult
from ..factory.review import (
    ReviewDecision,
    ReviewDecisionResult,
    ReviewQueue,
    VariantEdit,
    VariantEditResult,
)
from ..factory.schedule import (
    AccountLimitBody,
    BudgetAlert,
    BudgetBody,
    BundleView,
    Digest,
    LiveUrlBody,
    PlanRequest,
    PlanResult,
    PostingAccountView,
    ScheduleOverview,
    SlotView,
    SubmissionUpdate,
    SubmissionView,
)
from ..factory.service import (
    FactoryFolderRequest,
    FactoryMomentView,
    FactoryOverview,
    FactoryQAResult,
    qa_results,
)
from ..social.security import SocialUser

router = APIRouter(prefix="/v1/factory", tags=["Clip Factory"])


@router.get("", response_model=FactoryOverview, operation_id="getFactory")
def overview(request: Request, user: SocialUser, campaignId: str | None = None):
    """Watched folders, imported sources, clips in each stage and today's spend."""
    return request.app.state.factory.overview(user, campaignId)


@router.post("/folders", response_model=FactoryOverview, operation_id="addWatchFolder")
def add_folder(body: FactoryFolderRequest, request: Request, user: SocialUser):
    """Watch a local folder (under WATCH_FOLDER_ROOT) or an S3/Spaces prefix for a campaign."""
    return request.app.state.factory.add_folder(user, body)


@router.delete("/folders/{id}", response_model=FactoryOverview, operation_id="removeWatchFolder")
def remove_folder(id: str, request: Request, user: SocialUser):
    return request.app.state.factory.remove_folder(user, id)


@router.post("/scan", response_model=FactoryOverview, operation_id="scanWatchFolders")
def scan(request: Request, user: SocialUser):
    """Scan the watched folders now instead of waiting for the next pass."""
    return request.app.state.factory.scan(user)


@router.get(
    "/projects/{id}/moments", response_model=list[FactoryMomentView], operation_id="listMoments"
)
def moments(id: str, request: Request, user: SocialUser):
    """Mined moments of a source, best first, with scores, reasons and variants."""
    return request.app.state.factory.moments(user, id)


@router.post(
    "/moments/{id}/approve", response_model=list[FactoryMomentView], operation_id="approveMoment"
)
def approve(id: str, request: Request, user: SocialUser):
    """Approve a moment for rendering: its variants are planned and queued."""
    return request.app.state.factory.approve_moment(user, id)


@router.get("/variants/{id}/qa", response_model=list[FactoryQAResult], operation_id="listVariantQA")
def variant_qa(id: str, request: Request, user: SocialUser):
    """Every automatic QA check run on a variant's renders, with its reason."""
    return qa_results(request.app.state.factory, user, id)


# ---------- review queue ----------


@router.get("/review", response_model=ReviewQueue, operation_id="getReviewQueue")
def review_queue(request: Request, user: SocialUser, campaignId: str | None = None):
    """Moments with QA-passed variants, best score first, plus today's review pace."""
    return request.app.state.review.queue(user, campaignId)


@router.post("/review/{momentId}", response_model=ReviewDecisionResult, operation_id="decideMoment")
def decide(momentId: str, body: ReviewDecision, request: Request, user: SocialUser):
    """Approve one variant (the others become not chosen) or reject the moment with a
    reason. Deciding again replaces the earlier decision."""
    return request.app.state.review.decide(user, momentId, body)


@router.post("/variants/{id}/edit", response_model=VariantEditResult, operation_id="editVariant")
def edit_variant(id: str, body: VariantEdit, request: Request, user: SocialUser):
    """Change the hook line or caption style; the variant is rendered and checked again."""
    return request.app.state.review.edit(user, id, body)


# ---------- accounts, scheduling, submissions ----------


@router.get(
    "/accounts", response_model=list[PostingAccountView], operation_id="listPostingAccounts"
)
def posting_accounts(request: Request, user: SocialUser):
    """Every account mapped to a campaign, with its posting limits (null = not set yet)."""
    return request.app.state.schedule.posting_accounts(user)


@router.put(
    "/accounts/limits", response_model=list[PostingAccountView], operation_id="savePostingLimits"
)
def save_limits(body: AccountLimitBody, request: Request, user: SocialUser):
    """Daily cap, minimum spacing and posting window for one account (required to schedule)."""
    return request.app.state.schedule.save_limits(user, body)


@router.post("/schedule/plan", response_model=PlanResult, operation_id="planSchedule")
def plan(body: PlanRequest, request: Request, user: SocialUser):
    """Schedule approved cuts on allowed accounts within their limits; lists what was skipped and why."""
    return request.app.state.schedule.plan(user, body)


@router.get("/schedule", response_model=ScheduleOverview, operation_id="getSchedule")
def schedule(request: Request, user: SocialUser):
    """Upcoming posts, manual bundles due, posts ready to submit and budget alerts."""
    return request.app.state.schedule.overview(user)


@router.get("/slots/{id}/bundle", response_model=BundleView, operation_id="getManualBundle")
def bundle(id: str, request: Request, user: SocialUser):
    """The MP4, caption and checklist for posting a slot by hand."""
    return request.app.state.schedule.bundle(user, id)


@router.post("/slots/{id}/live", response_model=SlotView, operation_id="logSlotLive")
def live(id: str, body: LiveUrlBody, request: Request, user: SocialUser):
    """Paste the live link of a manual post; it is checked, logged and ready to submit."""
    return request.app.state.schedule.record_live(user, id, body)


@router.post("/slots/{id}/cancel", response_model=SlotView, operation_id="cancelSlot")
def cancel_slot(id: str, request: Request, user: SocialUser):
    return request.app.state.schedule.cancel(user, id)


@router.patch("/submissions/{id}", response_model=SubmissionView, operation_id="updateSubmission")
def update_submission(id: str, body: SubmissionUpdate, request: Request, user: SocialUser):
    """Mark a post submitted to its campaign, then approved, rejected (with reason) or appealed."""
    return request.app.state.schedule.update_submission(user, id, body)


@router.put(
    "/campaigns/{id}/budget", response_model=list[BudgetAlert], operation_id="setCampaignBudget"
)
def set_budget(id: str, body: BudgetBody, request: Request, user: SocialUser):
    """The campaign's remaining budget and the level to warn at; returns current alerts."""
    return request.app.state.schedule.set_budget(user, id, body)


@router.get("/digest", response_model=Digest, operation_id="getDigest")
def digest(request: Request, user: SocialUser):
    """Today's to-do: manual posts due, posts to submit, budgets running low."""
    return request.app.state.schedule.digest(user)


# ---------- learning loop ----------


@router.post("/timer/start", response_model=TimerView, operation_id="startTimer")
def start_timer(body: TimerStart, request: Request, user: SocialUser):
    """Start timing work on a campaign (stops any other running timer)."""
    return request.app.state.learning.start_timer(user, body.campaignId)


@router.post("/timer/stop", response_model=TimerView, operation_id="stopTimer")
def stop_timer(request: Request, user: SocialUser):
    return request.app.state.learning.stop_timer(user)


@router.post("/submissions/{id}/views", response_model=ViewsResult, operation_id="enterViews")
def enter_views(id: str, body: ViewsEntry, request: Request, user: SocialUser):
    """Views typed in by hand, for platforms whose metrics aren't read automatically."""
    return request.app.state.metrics.enter(user, id, body.views)


@router.get("/report", response_model=ReportView, operation_id="getReport")
def report(request: Request, user: SocialUser, days: int = 7):
    """Earnings per hour, approval rates and what gets views, for the last `days` days."""
    return request.app.state.learning.report(user, max(1, min(days, 90)))


@router.put("/preferences", response_model=ReportView, operation_id="saveFactoryPreferences")
def preferences(body: PreferencesBody, request: Request, user: SocialUser):
    """The earnings-per-hour threshold below which campaigns are deprioritised."""
    return request.app.state.learning.set_preferences(user, body)


# ---------- ops ----------


@router.get("/ops", response_model=OpsView, operation_id="getFactoryOps")
def ops(request: Request, user: SocialUser):
    """Clips in each stage, today's spend against the caps, earnings, heartbeat, alerts."""
    return request.app.state.ops.view(user)


@router.put("/ops/caps", response_model=OpsView, operation_id="saveFactoryCaps")
def save_caps(body: CapsBody, request: Request, user: SocialUser):
    """Daily AI and GPU spending caps (empty = the server defaults)."""
    return request.app.state.ops.set_caps(user, body)


@router.post("/ops/resume-renders", response_model=OpsView, operation_id="resumeRenders")
def resume(request: Request, user: SocialUser):
    """Resume renders paused after repeated failures, before the pause runs out."""
    return request.app.state.ops.resume(user)
