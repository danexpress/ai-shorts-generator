"""Views and retention of the creator's own live posts, and what they earn.

Official APIs only, read-only, for the creator's connected accounts:
- YouTube Data API `videos.list` (statistics) with the existing youtube.readonly scope;
  average view percentage from the YouTube Analytics API when METRICS_YOUTUBE_RETENTION
  is on (scope yt-analytics.readonly);
- TikTok `video/query` (view_count) when METRICS_TIKTOK is on (scope video.list);
- Instagram Graph media insights (views) when METRICS_INSTAGRAM is on;
- X post public metrics (impression_count) when METRICS_X is on (paid reads).
Anything else is typed in by hand. Snapshots are kept, so views can be followed over time.
"""

import logging
import re
import time
from datetime import UTC, datetime

import httpx
from pydantic import BaseModel
from sqlalchemy import func, select

from ..campaigns.db_models import CampaignAccountRecord, CampaignPostRecord, CampaignRecord
from ..errors import ApiError
from ..social.db_models import PublishJob
from ..store import oid
from .db_models import MetricSnapshotRecord, SubmissionRecord

logger = logging.getLogger(__name__)
REFRESH_MS = 6 * 3_600_000  # pull each post at most every 6 hours
FOLLOW_DAYS = 30  # stop pulling posts older than this


class ViewsResult(BaseModel):
    submission_id: str
    views: int
    estimated_earnings_usd: float


def estimated_earnings(views: int | None, campaign) -> float:
    """$0 below the campaign's minimum views, else views/1000 × CPM, capped per clip."""
    if not views or not campaign or not campaign.cpm:
        return 0.0
    if campaign.min_views and views < campaign.min_views:
        return 0.0
    amount = views / 1000 * campaign.cpm
    if campaign.max_payout_per_clip is not None:
        amount = min(amount, campaign.max_payout_per_clip)
    return round(amount, 2)


def post_id_from_url(platform: str, url: str) -> str | None:
    patterns = {
        "youtube": r"(?:shorts/|watch\?v=|youtu\.be/)([\w-]{6,})",
        "tiktok": r"/video/(\d+)",
        "x": r"/status/(\d+)",
    }
    match = re.search(patterns.get(platform, r"$^"), url or "")
    return match.group(1) if match else None


class MetricsClient:
    """Read-only calls to each platform's official API (injectable transport for tests)."""

    def __init__(self, settings, transport=None):
        self.settings, self.transport = settings, transport

    def get(self, token, method, url, **kwargs):
        with httpx.Client(timeout=30, transport=self.transport) as http:
            response = http.request(
                method, url, headers={"Authorization": f"Bearer {token}"}, **kwargs
            )
        if response.status_code in (401, 403):
            raise PermissionError(response.status_code)
        response.raise_for_status()
        return response.json()

    def enabled(self, platform: str) -> bool:
        return {
            "youtube": True,
            "tiktok": self.settings.metrics_tiktok,
            "instagram": self.settings.metrics_instagram,
            "x": self.settings.metrics_x,
        }[platform]

    def fetch(self, platform, token, post_id) -> tuple[int, float | None]:
        if platform == "youtube":
            data = self.get(
                token,
                "GET",
                "https://www.googleapis.com/youtube/v3/videos",
                params={"part": "statistics", "id": post_id},
            )
            items = data.get("items") or []
            if not items:
                raise LookupError("video not found")
            views = int(items[0]["statistics"].get("viewCount", 0))
            retention = None
            if self.settings.metrics_youtube_retention:
                try:
                    report = self.get(
                        token, "GET", "https://youtubeanalytics.googleapis.com/v2/reports",
                        params={"ids": "channel==MINE", "startDate": "2020-01-01",
                                "endDate": datetime.now(UTC).date().isoformat(),
                                "metrics": "averageViewPercentage", "filters": f"video=={post_id}"},
                    )  # fmt: skip
                    rows = report.get("rows") or []
                    retention = float(rows[0][0]) if rows else None
                except (PermissionError, httpx.HTTPError, KeyError, ValueError):
                    retention = None  # views still count
            return views, retention
        if platform == "tiktok":
            data = self.get(token, "POST", "https://open.tiktokapis.com/v2/video/query/",
                            params={"fields": "id,view_count"}, json={"filters": {"video_ids": [post_id]}})  # fmt: skip
            videos = (data.get("data") or {}).get("videos") or []
            if not videos:
                raise LookupError("video not found")
            return int(videos[0].get("view_count", 0)), None
        if platform == "instagram":
            data = self.get(
                token,
                "GET",
                f"https://graph.instagram.com/v26.0/{post_id}/insights",
                params={"metric": "views"},
            )
            for metric in data.get("data") or []:
                if metric.get("name") == "views":
                    return int(metric["values"][0]["value"]), None
            raise LookupError("no views metric")
        data = self.get(
            token,
            "GET",
            f"https://api.x.com/2/tweets/{post_id}",
            params={"tweet.fields": "public_metrics"},
        )
        return int(data["data"]["public_metrics"].get("impression_count", 0)), None


def latest_views(db, submission_id) -> MetricSnapshotRecord | None:
    return db.scalar(
        select(MetricSnapshotRecord)
        .where(MetricSnapshotRecord.submission_id == submission_id)
        .order_by(MetricSnapshotRecord.captured_at.desc())
        .limit(1)
    )


class MetricsService:
    def __init__(self, database, accounts, clock=time.time, client=None):
        self.database, self.accounts, self.clock = database, accounts, clock
        self.client = client or MetricsClient(accounts.settings if accounts else None)

    def now(self):
        return int(self.clock() * 1000)

    def record(self, db, submission, views, retention, source) -> None:
        db.add(
            MetricSnapshotRecord(
                id=oid("met"),
                user_id=submission.user_id,
                submission_id=submission.id,
                source=source,
                views=int(views),
                avg_view_percentage=retention,
                captured_at=self.now(),
            )
        )

    def enter(self, user_id, submission_id, views: int) -> dict:
        """Views typed in by hand (any platform)."""
        with self.database.transaction() as db:
            submission = db.get(SubmissionRecord, submission_id)
            if not submission or submission.user_id != user_id:
                raise ApiError("NOT_FOUND", "Submission not found.", 404)
            self.record(db, submission, views, None, "manual")
            campaign = db.get(CampaignRecord, submission.campaign_id)
            return {
                "submission_id": submission.id,
                "views": views,
                "estimated_earnings_usd": estimated_earnings(views, campaign),
            }

    def targets(self):
        """(submission id, user, platform, social account, post id) due for a pull."""
        now = self.now()
        due = []
        with self.database.transaction() as db:
            for submission in db.scalars(
                select(SubmissionRecord).where(
                    SubmissionRecord.created_at >= now - FOLLOW_DAYS * 86_400_000
                )
            ):
                last = db.scalar(
                    select(func.max(MetricSnapshotRecord.captured_at)).where(
                        MetricSnapshotRecord.submission_id == submission.id,
                        MetricSnapshotRecord.source == "api",
                    )
                )
                if last and last > now - REFRESH_MS:
                    continue
                post = db.get(CampaignPostRecord, submission.campaign_post_id)
                account = (
                    db.get(CampaignAccountRecord, post.campaign_account_id)
                    if post and post.campaign_account_id
                    else None
                )
                job = (
                    db.get(PublishJob, post.publish_job_id)
                    if post and post.publish_job_id
                    else None
                )
                social_id = (account.social_account_id if account else None) or (
                    job.social_account_id if job else None
                )
                if not social_id or not self.client.enabled(submission.platform):
                    continue  # posted from a handle only, or this platform's metrics are off
                post_id = (job.platform_post_id if job else None) or post_id_from_url(
                    submission.platform, submission.live_url
                )
                if post_id:
                    due.append(
                        (submission.id, submission.user_id, submission.platform, social_id, post_id)
                    )
        return due

    def pull(self) -> int:
        """Fetch views for due posts from the official APIs; returns how many updated."""
        updated = 0
        for submission_id, user_id, platform, social_id, post_id in self.targets():
            try:
                token = self.accounts.token(social_id, user_id, platform)
                views, retention = self.client.fetch(platform, token, post_id)
            except Exception as exc:  # noqa: BLE001 - one post failing never stops the others
                logger.info(
                    "Metrics for %s on %s unavailable: %s",
                    submission_id,
                    platform,
                    type(exc).__name__,
                )
                continue
            with self.database.transaction() as db:
                submission = db.get(SubmissionRecord, submission_id)
                if submission:
                    self.record(db, submission, views, retention, "api")
                    updated += 1
        return updated
