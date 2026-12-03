"""Campaign API schemas."""

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from ..social.models import SocialInput, SocialPlatform

CampaignPlatform = Literal["content_rewards", "vyro", "clipping_net", "other"]
DisclosurePlacement = Literal["none", "caption", "on_screen", "both"]
CampaignStatus = Literal["draft", "active", "paused", "ended"]

# Every field the brief extraction may fill, in form order.
CAMPAIGN_FIELDS = (
    "name",
    "platform",
    "url",
    "cpm",
    "max_payout_per_clip",
    "min_views",
    "allowed_platforms",
    "required_text",
    "required_hashtags",
    "required_mentions",
    "required_links",
    "disclosure_text",
    "disclosure_placement",
    "disclosure_seconds",
    "banned_styles",
    "min_seconds",
    "max_seconds",
    "pre_approval",
    "repost_limit",
)


def unique(values: list[str]) -> list[str]:
    seen, result = set(), []
    for value in values:
        key = value.lower()
        if value and key not in seen:
            seen.add(key)
            result.append(value)
    return result


class CampaignBody(SocialInput):
    name: str = Field(min_length=1, max_length=200)
    platform: CampaignPlatform = "other"
    url: str | None = Field(default=None, max_length=2000)
    cpm: float | None = Field(default=None, ge=0, le=10_000)
    max_payout_per_clip: float | None = Field(default=None, ge=0, le=1_000_000)
    min_views: int | None = Field(default=None, ge=0)
    allowed_platforms: list[SocialPlatform] = Field(default_factory=list, max_length=4)
    required_text: list[str] = Field(default_factory=list, max_length=20)
    required_hashtags: list[str] = Field(default_factory=list, max_length=30)
    required_mentions: list[str] = Field(default_factory=list, max_length=20)
    required_links: list[str] = Field(default_factory=list, max_length=10)
    disclosure_text: str | None = Field(default=None, max_length=300)
    disclosure_placement: DisclosurePlacement = "none"
    disclosure_seconds: float = Field(default=3, ge=0.5, le=30)
    banned_styles: str | None = Field(default=None, max_length=4000)
    min_seconds: float | None = Field(default=None, ge=0, le=600)
    max_seconds: float | None = Field(default=None, ge=1, le=600)
    pre_approval: bool = False
    repost_limit: int = Field(default=1, ge=1, le=100)
    status: CampaignStatus = "draft"
    notes: str | None = Field(default=None, max_length=10_000)
    brief: str | None = Field(default=None, max_length=50_000)

    @field_validator("url")
    @classmethod
    def http_url(cls, value):
        if value and not re.match(r"https?://", value):
            raise ValueError("Use an http(s) link")
        return value or None

    @field_validator("required_hashtags")
    @classmethod
    def hashtags(cls, value):
        tags = ["#" + v.strip().lstrip("#") for v in value if v.strip().lstrip("#")]
        if any(not re.fullmatch(r"#[\w]{1,100}", tag) for tag in tags):
            raise ValueError("Hashtags are letters, numbers and underscores")
        return unique(tags)

    @field_validator("required_mentions")
    @classmethod
    def mentions(cls, value):
        handles = ["@" + v.strip().lstrip("@") for v in value if v.strip().lstrip("@")]
        if any(not re.fullmatch(r"@[\w.]{1,100}", h) for h in handles):
            raise ValueError("Mentions are letters, numbers, dots and underscores")
        return unique(handles)

    @field_validator("required_text", "required_links", "allowed_platforms")
    @classmethod
    def no_duplicates(cls, value):
        return unique([v.strip() for v in value])

    @model_validator(mode="after")
    def consistent(self):
        if self.min_seconds and self.max_seconds and self.min_seconds > self.max_seconds:
            raise ValueError("The minimum length is longer than the maximum")
        if self.disclosure_placement != "none" and not self.disclosure_text:
            raise ValueError("Add the disclosure text, or set its placement to none")
        return self


class CampaignView(CampaignBody):
    id: str
    sources: list[str]  # project ids supplied as this campaign's footage
    created_at: int
    updated_at: int


class CampaignBriefRequest(SocialInput):
    brief: str = Field(min_length=20, max_length=50_000)


class CampaignBriefDraft(BaseModel):
    """Extracted values for the creator to confirm. Never saved by the extraction."""

    draft: dict
    found: list[str]  # fields the brief stated
    missing: list[str]  # fields left at defaults for the creator to fill
    notes: list[str]


class CampaignSourceRequest(SocialInput):
    projectId: str = Field(min_length=1, max_length=40)


class CampaignCheckRequest(SocialInput):
    """What to check: a suggested clip (before render) or a render (before posting)."""

    projectId: str | None = Field(default=None, max_length=40)
    clipId: str | None = Field(default=None, max_length=40)
    renderId: str | None = Field(default=None, max_length=40)
    platform: SocialPlatform | None = None
    caption: str | None = Field(default=None, max_length=5000)
    burnDisclosure: bool = False

    @model_validator(mode="after")
    def target(self):
        if not self.renderId and not (self.projectId and self.clipId):
            raise ValueError("Give a renderId, or a projectId and clipId")
        return self


class CampaignRuleResult(BaseModel):
    rule: str
    status: Literal["pass", "fail", "manual"]
    message: str


class CampaignCheckResult(BaseModel):
    ok: bool  # no rule failed (manual rules need the creator's own review)
    campaignId: str
    stage: Literal["render", "post"]
    rules: list[CampaignRuleResult]
