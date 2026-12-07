"""Request/response models preserve the frontend's camelCase field names."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

Goal = Literal["educational", "entertaining", "viral"]
ProjectState = Literal[
    "draft",
    "uploading",
    "transcribing",
    "analyzing",
    "ready",
    "failed",
    "canceled",
    "expired",
    "deleted",
]
JobType = Literal["process", "analysis"]
Stage = Literal["transcribing", "analyzing"]


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class SignInRequest(RequestModel):
    email: str = Field(min_length=3, max_length=254)
    password: SecretStr = Field(min_length=1, max_length=1024)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        value = value.strip().lower()
        if "@" not in value:
            raise ValueError("Invalid email")
        return value


class Guidance(RequestModel):
    goal: Goal
    instruction: str = Field(default="", max_length=200)
    avoid: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("instruction", mode="before")
    @classmethod
    def clean_instruction(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("avoid")
    @classmethod
    def clean_avoid(cls, value):
        value = [item.strip() for item in value if item.strip()]
        if any(len(item) > 40 for item in value):
            raise ValueError("Topics must have at most 40 characters")
        return value


class UploadRequest(RequestModel):
    fileName: str = Field(min_length=1, max_length=255)
    title: str | None = Field(default=None, max_length=255)
    mimeType: str = Field(max_length=128)
    sizeBytes: int = Field(ge=0)
    durationSec: float
    width: int = Field(ge=0)
    height: int = Field(ge=0)
    fps: float = Field(ge=0)
    hasVideo: bool
    hasAudio: bool


class SegmentEdit(RequestModel):
    id: str
    text: str = Field(min_length=1, max_length=2000)

    @field_validator("text", mode="before")
    @classmethod
    def clean_text(cls, value):
        return value.strip() if isinstance(value, str) else value


class TranscriptEdit(RequestModel):
    segments: list[SegmentEdit]


class RetryRequest(RequestModel):
    pass


class User(BaseModel):
    id: str
    email: str
    displayName: str
    role: Literal["creator", "operator"]
    avatarUrl: str | None = None
    googleLinked: bool = False


class UsageSummary(BaseModel):
    usedMinutes: int
    limitMinutes: int | None
    remainingMinutes: int | None


class LedgerEntry(BaseModel):
    id: str
    userId: str
    projectId: str
    jobId: str | None
    usageType: str
    processedSeconds: int
    adjustmentSeconds: int
    createdAt: int


class AiUsage(BaseModel):
    """This month's AI actions (regenerated moments, Story scripts and previews) and the
    tokens all model calls used. Limits are null with unlimited usage."""

    usedActions: int
    limitActions: int | None
    remainingActions: int | None
    inputTokens: int
    outputTokens: int


class Usage(UsageSummary):
    entries: list[LedgerEntry]
    ai: AiUsage


class ActiveJob(BaseModel):
    id: str
    projectId: str
    type: JobType
    stage: Stage


class Session(BaseModel):
    user: User
    csrfToken: str | None = None
    features: dict[str, bool]
    usage: UsageSummary
    activeJob: ActiveJob | None


class AccountDeletion(RequestModel):
    # Re-typed account email: a deliberate confirmation (Google users have no password).
    confirmEmail: str = Field(min_length=3, max_length=254)


class AccountDeleted(BaseModel):
    ok: Literal[True] = True
    # Platforms whose stored tokens were deleted and revoked at the provider, and
    # those where provider revocation failed (stored tokens are deleted regardless).
    revokedPlatforms: list[str]
    notRevokedPlatforms: list[str]


class AuthOptions(BaseModel):
    google: bool
    password: bool


class RefreshResult(BaseModel):
    csrfToken: str
    expiresIn: int


class LoginResponse(Session):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int


class Project(BaseModel):
    id: str
    name: str
    sourceType: Literal["upload", "youtube_url", "story"]
    status: ProjectState
    durationSec: float
    width: int
    height: int
    fps: float
    sizeBytes: int
    language: str | None = None
    goal: Goal | None = None
    instruction: str = ""
    avoid: list[str] = Field(default_factory=list)
    createdAt: int
    suggestionCount: int = 0
    renderCount: int = 0
    sourceExpiresAt: int | None = None
    sourceExpired: bool = False
    analysisExpiresAt: int | None = None
    clipsStale: bool = False
    failureCode: str | None = None
    transcriptRevision: int | None = None


class UploadSession(BaseModel):
    uploadId: str
    projectId: str
    uploadUrl: str
    expiresAt: int
    project: Project


class PlaybackLink(BaseModel):
    url: str
    expiresAt: int


class MediaUploadResult(BaseModel):
    ok: bool
    bytes: int


class Status(BaseModel):
    projectId: str
    status: ProjectState
    jobId: str | None
    jobType: JobType | None
    stage: Stage | None
    progress: float = Field(ge=0, le=1)
    failureCode: str | None
    regenError: str | None
    canCancel: bool
    canRetry: bool


class Word(BaseModel):
    w: str
    s: float
    e: float


class Segment(BaseModel):
    id: str
    start: float
    end: float
    text: str
    timing: Literal["word", "segment"]
    words: list[Word]


class Transcript(BaseModel):
    projectId: str
    language: str
    revision: int
    userCorrected: bool
    segments: list[Segment]


class Download(BaseModel):
    kind: Literal["txt", "json", "mp4", "srt", "ass"]
    filename: str
    url: str
    bytes: int
    downloadUrl: str | None = None
    renderId: str | None = None


Framing = Literal["fit", "crop"]


class RenderRequest(RequestModel):
    clipId: str
    resolution: Literal[720, 1080] = 1080
    # Burn in the clip's caption track (when the clip contains speech).
    captions: bool = True
    captionPreset: str | None = Field(default=None, max_length=40)
    framing: Framing = "crop"
    # Campaign footage only: burn the campaign's disclosure into the first seconds.
    burnDisclosure: bool = False


class CaptionWord(BaseModel):
    text: str
    start: float
    end: float
    estimated: bool = False


class CaptionChunk(BaseModel):
    id: str
    start: float
    end: float
    words: list[CaptionWord]


class CaptionTrack(BaseModel):
    projectId: str
    clipId: str
    clipStart: float
    clipEnd: float
    preset: str
    keepFillers: bool
    edited: bool
    stale: bool
    transcriptRevision: int
    chunks: list[CaptionChunk]


class CaptionWordEdit(RequestModel):
    text: str = Field(min_length=1, max_length=40)
    start: float
    end: float
    estimated: bool = False


class CaptionChunkEdit(RequestModel):
    words: list[CaptionWordEdit] = Field(max_length=8)


class CaptionTrackEdit(RequestModel):
    preset: str | None = Field(default=None, max_length=40)
    keepFillers: bool | None = None
    # Replaces the caption text/timing; chunk timing is recomputed from the words.
    chunks: list[CaptionChunkEdit] | None = Field(default=None, max_length=2000)
    # Rebuild from the transcript, discarding edits.
    reset: bool = False


class ClipTimingEdit(RequestModel):
    start: float | None = Field(default=None, ge=0)
    end: float | None = Field(default=None, gt=0)
    # Restore the AI's suggested start and end.
    reset: bool = False
    # Allow rebuilding hand-edited captions for the new range.
    resetCaptions: bool = False


class CaptionStyle(BaseModel):
    font_name: str
    font_size: int
    text_color: str
    active_color: str
    outline_color: str
    outline: float
    shadow: float
    shadow_color: str
    shadow_opacity: float
    inactive_opacity: float
    active_scale: int
    uppercase: bool
    letter_spacing: float
    line_height: float
    position: float
    css_font_size: float
    max_width: float


class CaptionPresetInfo(BaseModel):
    id: str
    label: str
    description: str
    style: CaptionStyle


class RenderedClip(BaseModel):
    id: str
    projectId: str
    clipId: str
    filename: str
    resolution: Literal[720, 1080]
    durationSec: float
    bytes: int
    createdAt: int
    expiresAt: int
    url: str
    downloadUrl: str
    framing: Framing = "fit"
    captions: bool = False
    captionPreset: str | None = None
    # The burned-in campaign disclosure, {text, start, end} in seconds, when there is one.
    disclosure: dict | None = None


class Scores(BaseModel):
    hook: float = Field(ge=0, le=100)
    value: float = Field(ge=0, le=100)
    standalone: float = Field(ge=0, le=100)
    visual: float = Field(ge=0, le=100)


class ClipSignals(BaseModel):
    loudnessLu: float
    sceneChanges: int
    adjustment: float


class Clip(BaseModel):
    id: str
    projectId: str
    runId: str
    rank: int
    start: float
    end: float
    duration: float
    hook: str
    # Sub-scores from the demo analyzer; LLM highlights report only `combined`.
    scores: Scores | None = None
    combined: int
    reason: str
    tags: list[str]
    # Present when loudness/scene re-ranking (HIGHLIGHT_SIGNALS) adjusted the score.
    signals: ClipSignals | None = None
    # The AI's original timing, present once the creator has moved start or end.
    aiStart: float | None = None
    aiEnd: float | None = None


class Clips(BaseModel):
    runId: str | None = None
    goal: Goal | None = None
    instruction: str = ""
    avoid: list[str] = Field(default_factory=list)
    stale: bool = False
    promptVersion: str = "demo-v1"
    modelName: str = "demo-simulator"
    clips: list[Clip] = Field(default_factory=list)


class Ok(BaseModel):
    ok: Literal[True] = True


class Deleted(Ok):
    deletionQueued: Literal[True] = True


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorDetail


class ClipTiming(BaseModel):
    clip: Clip
    captions: CaptionTrack
