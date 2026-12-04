"""Server-only credentials and explicit rollout/audit settings."""

import os
from dataclasses import dataclass, field
from urllib.parse import urlparse

PLATFORMS = ("youtube", "tiktok", "x", "instagram")
# Platforms whose OAuth requires HTTPS redirects even for local development.
HTTPS_ONLY = {"tiktok", "instagram"}


def flag(name):
    return os.environ.get(name, "false").lower() in {"true", "1", "yes"}


@dataclass(frozen=True)
class SocialSettings:
    public_url: str = field(
        default_factory=lambda: os.getenv("BACKEND_PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/")
    )
    frontend_url: str = field(
        default_factory=lambda: os.getenv("FRONTEND_PUBLIC_URL", "http://127.0.0.1:3000").rstrip(
            "/"
        )
    )
    encryption_keys: str = field(
        default_factory=lambda: os.getenv("SOCIAL_TOKEN_ENCRYPTION_KEYS", ""), repr=False
    )
    # Optional AWS KMS envelope encryption for stored tokens (`uv sync --extra kms`).
    kms_key_id: str = field(default_factory=lambda: os.getenv("TOKEN_KMS_KEY_ID", "").strip())
    kms_region: str = field(default_factory=lambda: os.getenv("TOKEN_KMS_REGION", "").strip())
    allow_local_http: bool = field(default_factory=lambda: flag("SOCIAL_ALLOW_INSECURE_LOCALHOST"))
    enabled: dict = field(
        default_factory=lambda: {p: flag(f"ENABLE_{p.upper()}_PUBLISHING") for p in PLATFORMS}
    )
    clients: dict = field(
        default_factory=lambda: {
            p: {
                "id": os.getenv(f"{p.upper()}_CLIENT_ID", ""),
                "secret": os.getenv(f"{p.upper()}_CLIENT_SECRET", ""),
            }
            for p in PLATFORMS
        },
        repr=False,
    )
    # SOCIAL_ADAPTER_<PLATFORM>=package.module:Class replaces a built-in adapter.
    adapter_overrides: dict = field(
        default_factory=lambda: {
            p: os.environ[f"SOCIAL_ADAPTER_{p.upper()}"].strip()
            for p in PLATFORMS
            if os.environ.get(f"SOCIAL_ADAPTER_{p.upper()}", "").strip()
        }
    )
    youtube_verified: bool = field(default_factory=lambda: flag("YOUTUBE_PUBLISHING_VERIFIED"))
    # YouTube Data API defaults: videos.insert has its own bucket of 100 calls/day;
    # other calls share 10,000 units/day. Raise them after Google grants more quota.
    # USD charged by the X API per published post (media upload + post), for cost logs.
    x_cost_per_post: float = field(default_factory=lambda: float(os.getenv("X_COST_PER_POST", "0")))
    youtube_daily_uploads: int = field(
        default_factory=lambda: int(os.getenv("YOUTUBE_DAILY_UPLOADS", "100"))
    )
    youtube_daily_units: int = field(
        default_factory=lambda: int(os.getenv("YOUTUBE_DAILY_UNITS", "10000"))
    )
    tiktok_audited: bool = field(default_factory=lambda: flag("TIKTOK_PUBLISHING_AUDITED"))
    # Clip Factory metrics from official APIs for the creator's own posts. YouTube view
    # counts use the existing youtube.readonly scope. The others need an extra read-only
    # permission the platform must have approved for this app (and a reconnect), or cost
    # money (X reads), so they are off until turned on.
    metrics_youtube_retention: bool = field(
        default_factory=lambda: flag("METRICS_YOUTUBE_RETENTION")
    )
    metrics_tiktok: bool = field(default_factory=lambda: flag("METRICS_TIKTOK"))
    metrics_instagram: bool = field(default_factory=lambda: flag("METRICS_INSTAGRAM"))
    metrics_x: bool = field(default_factory=lambda: flag("METRICS_X"))
    # Meta App Review approved Advanced Access for instagram_business_content_publish.
    instagram_approved: bool = field(default_factory=lambda: flag("INSTAGRAM_PUBLISHING_APPROVED"))
    copy_url: str = field(default_factory=lambda: os.getenv("SOCIAL_COPY_API_URL", ""))
    copy_key: str = field(default_factory=lambda: os.getenv("SOCIAL_COPY_API_KEY", ""), repr=False)
    copy_model: str = field(default_factory=lambda: os.getenv("SOCIAL_COPY_MODEL", ""))
    max_attempts: int = 4
    lease_seconds: int = 180
    rate_limit: int = 6

    def callback(self, platform):
        return f"{self.public_url}/v1/social-accounts/{platform}/callback"

    def valid_url(self, url, platform=None):
        parsed = urlparse(url)
        return bool(
            parsed.hostname
            and not parsed.username
            and not parsed.password
            and not parsed.query
            and not parsed.fragment
            and (
                parsed.scheme == "https"
                or (
                    self.allow_local_http
                    and platform not in HTTPS_ONLY
                    and parsed.scheme == "http"
                    and parsed.hostname in {"localhost", "127.0.0.1"}
                )
            )
        )

    def available(self, platform, adapter=None):
        client = self.clients.get(platform, {})
        needs_client = getattr(adapter, "requires_client_credentials", True)
        return bool(
            self.enabled.get(platform)
            and (not needs_client or (client.get("id") and client.get("secret")))
            and (self.encryption_keys or self.kms_key_id)
            and self.valid_url(self.public_url, platform)
            and self.valid_url(self.frontend_url, platform)
        )

    def notice(self, platform, adapter=None):
        if not self.available(platform, adapter):
            return "This connection is not enabled yet. Your workspace administrator needs to finish setup."
        if platform == "youtube" and not self.youtube_verified:
            return "This YouTube integration is configured for private uploads until its API project is verified."
        if platform == "instagram" and not self.instagram_approved:
            return "Instagram app review pending: only accounts with a role on the Meta app can connect and post."
        if platform == "tiktok" and not self.tiktok_audited:
            return "TikTok audit pending: only private accounts and Only me posts are supported."
        return None
