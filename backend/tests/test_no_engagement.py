"""No fake engagement: the app posts the creator's own clips and reads status, nothing else.

There is no code that likes, follows, comments, reposts, bookmarks, subscribes, rates,
or buys or inflates views. These tests fail if such a path is added, so it gets a review.
"""

import importlib
import inspect
import re
from pathlib import Path

from app.social.adapters import BUILTIN

ROOT = Path(__file__).resolve().parents[2]

# Every public method a platform adapter has: connecting, publishing, status, limits.
REVIEWED_METHODS = {
    "authorization_options", "call", "connect", "create_post", "creator_info", "disconnect",
    "exchange", "get_status", "identity", "processing", "publish", "quota_costs", "quota_limits",
    "refresh_token", "set_thumbnail", "status_step", "token_request", "upload_complete", "validate",
}  # fmt: skip

# Every OAuth scope requested: profile, upload/publish and reading own posts. None can like,
# comment, follow, or manage another account.
REVIEWED_SCOPES = {
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "user.info.basic",
    "video.publish",
    "tweet.read",
    "tweet.write",
    "users.read",
    "media.write",
    "offline.access",
    "instagram_business_basic",
    "instagram_business_content_publish",
    # Read-only metrics permissions, requested only when a METRICS_* setting is on.
    "https://www.googleapis.com/auth/yt-analytics.readonly",
    "video.list",
    "instagram_business_manage_insights",
}

ENGAGEMENT = re.compile(
    r"""
    videos\.rate | /videos/rate | commentThreads | comments\.insert | subscriptions\.insert
    | /youtube/v3/(comments|subscriptions)                          # YouTube
    | /2/users/[^"']*/(likes|following|retweets|bookmarks|blocking|muting)
    | /2/tweets/[^"']*/(retweeted_by|liking_users) | liked_tweets      # X
    | /v2/(video|comment|user)/(like|follow|comment)                  # TikTok
    | /(comments|likes|replies)["'?]                                   # Graph-style edges
    | buy[\s_-]?(views|likes|followers) | view[\s_-]?bot | engagement[\s_-]?pod
    | auto[\s_-]?(like|follow|comment|repost|retweet)
    | fake[\s_-]?(views|likes|engagement|followers)
    """,
    re.IGNORECASE | re.VERBOSE,
)


def adapter_classes():
    for platform, spec in BUILTIN.items():
        module, name = spec.rsplit(":", 1) if ":" in spec else spec.rsplit(".", 1)
        yield platform, getattr(importlib.import_module(module), name)


def test_adapters_only_publish_read_status_and_manage_the_connection():
    for platform, adapter in adapter_classes():
        methods = {
            name for name, value in inspect.getmembers(adapter)
            if callable(value) and not name.startswith("_")
        }  # fmt: skip
        assert methods <= REVIEWED_METHODS, (platform, methods - REVIEWED_METHODS)


def test_oauth_scopes_cannot_like_comment_or_follow():
    for platform, adapter in adapter_classes():
        assert set(adapter.scopes) <= REVIEWED_SCOPES, (
            platform,
            set(adapter.scopes) - REVIEWED_SCOPES,
        )


def test_no_engagement_endpoints_or_view_buying_anywhere():
    files = [
        *(ROOT / "backend" / "app").rglob("*.py"),
        *(ROOT / "backend" / "clipper").rglob("*.py"),
        *(ROOT / "frontend").glob("*.js"),
        *(ROOT / "frontend").glob("*.html"),
    ]
    assert files
    offenders = [
        f"{path.relative_to(ROOT)}: {match.group(0)}"
        for path in files
        for match in ENGAGEMENT.finditer(path.read_text(errors="ignore"))
    ]
    assert offenders == []


def test_the_pattern_catches_what_it_should():
    for sample in [
        'post("https://api.x.com/2/users/123/likes")',
        "youtube.videos.rate(id=..., rating='like')",
        "auto_follow(accounts)",
        "buy views package",
        '"https://graph.instagram.com/v26.0/1/comments"',
    ]:
        assert ENGAGEMENT.search(sample), sample
    for allowed in ["allow_comment", "comment_disabled", "allow_duet", "Allow comments"]:
        assert not ENGAGEMENT.search(allowed), allowed


# Posting goes through official platform APIs or the creator's own manual upload only.
AUTOMATION = re.compile(
    r"""
    \b(playwright|selenium|puppeteer|pyppeteer|undetected[_-]chromedriver|webdriver)\b
    | anti[\s_-]?detect | fingerprint[\s_-]?spoof | spoof(ed|ing)?[\s_-]?(user[\s_-]?agent|device)
    | rotat(e|ing)[\s_-]?prox(y|ies) | residential[\s_-]?prox | proxy[\s_-]?pool
    | account[\s_-]?farm | bulk[\s_-]?accounts? | sock[\s_-]?puppet
    """,
    re.IGNORECASE | re.VERBOSE,
)


def test_no_browser_automation_proxies_or_account_farming_in_the_app():
    files = [
        *(ROOT / "backend" / "app").rglob("*.py"),
        *(ROOT / "backend" / "clipper").rglob("*.py"),
        *(ROOT / "frontend").glob("*.js"),
        *(ROOT / "frontend").glob("*.html"),
    ]
    offenders = [
        f"{path.relative_to(ROOT)}: {match.group(0)}"
        for path in files
        for match in AUTOMATION.finditer(path.read_text(errors="ignore"))
    ]
    assert offenders == []
    dependencies = (ROOT / "backend" / "pyproject.toml").read_text().lower()
    for package in ("playwright", "selenium", "puppeteer", "undetected"):
        assert package not in dependencies


def test_the_automation_pattern_catches_what_it_should():
    for sample in ["from playwright.sync_api import sync_playwright", "rotating proxies", "antidetect browser",
                   "account farm", "selenium.webdriver"]:  # fmt: skip
        assert AUTOMATION.search(sample), sample
