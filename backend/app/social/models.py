"""Explicit public schemas: OAuth secrets/checkpoints are never serialized."""

from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

SocialPlatform = Literal["youtube", "tiktok", "x", "instagram"]


class SocialAccountView(BaseModel):
    id: str
    platform: SocialPlatform
    account_name: str
    username: str | None
    avatar_url: str | None
    status: Literal["connected", "reconnect_required"]
    label: str | None = None


class SocialCapability(BaseModel):
    platform: SocialPlatform
    enabled: bool
    notice: str | None
    private_only: bool = False


class SocialAccountsView(BaseModel):
    accounts: list[SocialAccountView]
    platforms: list[SocialCapability]
    copy_available: bool


class SocialConnectView(BaseModel):
    authorization_url: str


class SocialDisconnected(BaseModel):
    ok: bool = True


class SocialAccountLabel(BaseModel):
    label: str | None = Field(default=None, max_length=80)


from pydantic import ConfigDict, Field, field_validator, model_validator


class SocialInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    @field_validator("*", mode="after")
    @classmethod
    def clean(cls, value):
        if isinstance(value, str) and any(ord(c) < 32 and c not in "\n\t" for c in value):
            raise ValueError("Control characters are not supported")
        return value


class YouTubeCopy(SocialInput):
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(min_length=1, max_length=4800)
    hashtags: list[str] = Field(max_length=5)

    @model_validator(mode="after")
    def description_bytes(self):
        if len((self.description + "\n\n" + " ".join(self.hashtags)).encode("utf-8")) > 5000:
            raise ValueError("YouTube description and hashtags are too long")
        return self


class TikTokCopy(SocialInput):
    caption: str = Field(min_length=1, max_length=2200)
    hashtags: list[str] = Field(max_length=5)

    @model_validator(mode="after")
    def caption_length(self):
        if len((self.caption + " " + " ".join(self.hashtags)).encode("utf-16-le")) // 2 > 2200:
            raise ValueError("TikTok caption is too long")
        return self


class XCopy(SocialInput):
    text: str = Field(min_length=1, max_length=280)

    @field_validator("text")
    @classmethod
    def weighted_length(cls, value):
        # Conservative twitter-text weight bound; compound emoji/URLs may use less.
        weight = sum(
            1
            if ord(c) <= 0x10FF
            or 0x2000 <= ord(c) <= 0x200D
            or 0x2010 <= ord(c) <= 0x201F
            or 0x2032 <= ord(c) <= 0x2037
            else 2
            for c in value
        )
        if weight > 280:
            raise ValueError("X text is too long")
        return value


class InstagramCopy(SocialInput):
    caption: str = Field(min_length=1, max_length=2200)
    hashtags: list[str] = Field(max_length=30)

    @model_validator(mode="after")
    def limits(self):
        import re

        text = self.caption + ("\n\n" + " ".join(self.hashtags) if self.hashtags else "")
        if len(text) > 2200:
            raise ValueError("Instagram caption and hashtags are too long")
        if len(re.findall(r"(?<!\w)@\w+", text)) > 20:
            raise ValueError("Instagram allows at most 20 mentions")
        return self


# Copy model per platform; everything platform-keyed below derives from this.
COPY_MODELS = {"youtube": YouTubeCopy, "tiktok": TikTokCopy, "x": XCopy, "instagram": InstagramCopy}


class HashtagRules:
    @staticmethod
    def validate(content):
        import re

        tags = content.get("hashtags", [])
        if any(not re.fullmatch(r"#[\w]{1,50}", tag) for tag in tags) or len(
            {t.lower() for t in tags}
        ) != len(tags):
            raise ValueError("Invalid or duplicate hashtags")
        if any("<" in v or ">" in v for v in content.values() if isinstance(v, str)):
            raise ValueError("Markup is not supported")
        return content


class SocialCopyBundle(SocialInput):
    youtube: YouTubeCopy
    tiktok: TikTokCopy
    x: XCopy
    instagram: InstagramCopy


class SocialCopyView(BaseModel):
    content: dict[SocialPlatform, YouTubeCopy | TikTokCopy | XCopy | InstagramCopy] = Field(
        alias="copy"
    )
    updated_at: int | None = None
    source_transcript: str | None = None
    transcript_verified: bool = False


class SocialGenerateRequest(SocialInput):
    transcript_confirmed: bool = False
    platforms: list[SocialPlatform] = Field(
        default_factory=lambda: list(COPY_MODELS), min_length=1, max_length=len(COPY_MODELS)
    )

    @field_validator("platforms")
    @classmethod
    def unique(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("Duplicate platform")
        return value


class YouTubePost(YouTubeCopy):
    use_thumbnail: bool = False
    visibility: Literal["public", "unlisted", "private"] = "private"
    made_for_kids: bool = False
    contains_synthetic_media: bool = False


class TikTokPost(TikTokCopy):
    privacy: Literal[
        "PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY"
    ]
    allow_comment: bool = False
    allow_duet: bool = False
    allow_stitch: bool = False
    brand_content: bool = False
    brand_organic: bool = False
    is_aigc: bool = False
    consent: bool = False

    @model_validator(mode="after")
    def approval(self):
        if not self.consent or (self.brand_content and self.privacy == "SELF_ONLY"):
            raise ValueError("Consent and compatible branded-content visibility are required")
        return self


class InstagramPost(InstagramCopy):
    share_to_feed: bool = True  # also show the reel in the profile feed, not only Reels


class SocialPublishTarget(SocialInput):
    platform: SocialPlatform
    social_account_id: str = Field(min_length=1, max_length=40)
    youtube: YouTubePost | None = None
    tiktok: TikTokPost | None = None
    x: XCopy | None = None
    instagram: InstagramPost | None = None

    @model_validator(mode="after")
    def selected_metadata(self):
        if getattr(self, self.platform) is None or any(
            getattr(self, p) is not None for p in COPY_MODELS if p != self.platform
        ):
            raise ValueError("Provide only the selected platform metadata")
        HashtagRules.validate(getattr(self, self.platform).model_dump())
        return self


class SocialPublishRequest(SocialInput):
    targets: list[SocialPublishTarget] = Field(min_length=1, max_length=len(COPY_MODELS))
    approved: bool
    # Publish later instead of now: an ISO 8601 time with a timezone offset.
    scheduled_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def approval(self):
        if not self.approved or len({t.platform for t in self.targets}) != len(self.targets):
            raise ValueError("Explicit approval and unique platforms are required")
        return self


class SocialPublishJobView(BaseModel):
    id: str
    platform: SocialPlatform
    social_account_id: str | None
    account_name: str | None = None
    status: Literal[
        "scheduled", "queued", "uploading", "processing", "publishing", "published", "failed"
    ]
    scheduled_at: int | None = None
    attempt_count: int
    platform_post_id: str | None
    platform_post_url: str | None
    error_code: str | None
    error_message_safe: str | None
    retryable: bool
    published_at: int | None
    created_at: int
    updated_at: int


class SocialPublishBatchView(BaseModel):
    id: str
    render_id: str
    created_at: int
    scheduled_at: int | None = None
    jobs: list[SocialPublishJobView]


class SocialReschedule(SocialInput):
    scheduled_at: AwareDatetime


class SocialCreatorInfo(BaseModel):
    account_name: str
    username: str | None
    avatar_url: str | None
    privacy_options: list[str]
    comment_disabled: bool
    duet_disabled: bool
    stitch_disabled: bool
    max_duration: int


class SocialCopySave(SocialInput):
    content: dict[SocialPlatform, dict] = Field(alias="copy")

    @field_validator("content")
    @classmethod
    def typed_copy(cls, content):
        models = COPY_MODELS
        if not content:
            raise ValueError("Provide edited copy")
        return {
            p: HashtagRules.validate(models[p].model_validate(c).model_dump())
            for p, c in content.items()
        }


# ---------- Auto-posting: selected Shorts fill the creator's daily time slots ----------


class AutopostYouTube(SocialInput):
    visibility: Literal["public", "unlisted", "private"] = "public"
    made_for_kids: bool = False
    contains_synthetic_media: bool = False


class AutopostTikTok(SocialInput):
    # No default: the creator chooses who can see auto-posted TikToks.
    privacy: Literal[
        "PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY"
    ]
    allow_comment: bool = False
    allow_duet: bool = False
    allow_stitch: bool = False
    is_aigc: bool = False
    consent: bool = False

    @model_validator(mode="after")
    def agreed(self):
        if not self.consent:
            raise ValueError("Agree to TikTok's Music Usage Confirmation to auto-post")
        return self


class AutopostInstagram(SocialInput):
    share_to_feed: bool = True


class AutopostSettingsBody(SocialInput):
    timezone: str = Field(min_length=1, max_length=64)
    # Local posting times, "HH:MM" (24-hour).
    slots: list[str] = Field(min_length=1, max_length=12)
    platforms: list[SocialPlatform] = Field(min_length=1, max_length=len(COPY_MODELS))
    youtube: AutopostYouTube = Field(default_factory=AutopostYouTube)
    tiktok: AutopostTikTok | None = None
    instagram: AutopostInstagram = Field(default_factory=AutopostInstagram)
    # Which connected account posts for each platform (default: the oldest one).
    accounts: dict[SocialPlatform, str] = Field(default_factory=dict)

    @field_validator("timezone")
    @classmethod
    def known_zone(cls, value):
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Unknown timezone") from None
        return value

    @field_validator("slots")
    @classmethod
    def times(cls, value):
        import re

        if any(not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", s) for s in value):
            raise ValueError("Use 24-hour HH:MM times")
        if len(set(value)) != len(value):
            raise ValueError("Duplicate posting time")
        return sorted(value)

    @model_validator(mode="after")
    def platform_settings(self):
        if len(set(self.platforms)) != len(self.platforms):
            raise ValueError("Duplicate platform")
        if "tiktok" in self.platforms and self.tiktok is None:
            raise ValueError("Choose TikTok privacy and agree to TikTok's terms")
        return self


class AutopostEnqueue(SocialInput):
    render_ids: list[str] = Field(min_length=1, max_length=50)
    # Selecting Shorts approves posting them with AI-written copy at their slots.
    approved: bool

    @model_validator(mode="after")
    def explicit(self):
        if not self.approved or len(set(self.render_ids)) != len(self.render_ids):
            raise ValueError("Explicit approval and unique Shorts are required")
        return self


class AutopostItemView(BaseModel):
    id: str
    render_id: str
    title: str
    slot_at: int
    status: Literal["queued", "scheduled", "failed"]
    copy_ready: bool
    error_code: str | None
    error_message_safe: str | None
    created_at: int
    batch: SocialPublishBatchView | None = None
    url: str | None = None  # signed preview link while the render exists


class AutopostCandidate(BaseModel):
    render_id: str
    title: str
    project_name: str
    resolution: int
    duration_sec: float
    created_at: int
    expires_at: int
    url: str | None = None


class AutopostView(BaseModel):
    settings: AutopostSettingsBody | None
    items: list[AutopostItemView]
    candidates: list[AutopostCandidate]
