"""Where B-roll comes from, in priority order, each behind the same adapter interface:

1. CampaignAssets: files uploaded for the campaign (logos, product shots, recordings).
   Always preferred when the campaign has any that match.
2. Pexels and Pixabay: stock photos and videos through their official APIs, with
   free commercial licences. Their rules, as published (checked December 2026):
   - Pexels: 200 requests/hour and 20,000/month; show a prominent link to Pexels and
     credit photographers where possible; don't imply endorsement by people or brands
     shown. (Its API terms page was unavailable, so caching rules are unverified.)
   - Pixabay: 100 requests/60 s; search requests must be cached for 24 hours; images
     are downloaded to our server, never hotlinked; show where results come from; no
     systematic mass downloads; content showing brands or trademarks can't be used
     commercially in relation to goods and services.
   Only the chosen asset is downloaded (thumbnails are compared first), and each
   adapter keeps its own request budget and stops on HTTP 429.
3. AIImages: generated pictures (local FLUX, or Hugging Face Inference), shown with a
   slow Ken Burns move.

Never scrapes Google, YouTube or social platforms: only these official APIs.
"""

import hashlib
import json
import logging
import tempfile
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path

import httpx
from sqlalchemy import select

from .db_models import EditAssetRecord

logger = logging.getLogger(__name__)
SEARCH_CACHE_SECONDS = 24 * 3600
PER_SOURCE = 3  # candidates compared per source and moment
TIMEOUT = 30.0
MAX_DOWNLOAD = 60 * 1024 * 1024


class SourceUnavailable(RuntimeError):
    """Not configured, over its rate limit, or the service failed: try the next source."""


@dataclass
class Candidate:
    source: str  # campaign | pexels | pixabay | flux | hf
    kind: str  # campaign | stock | ai
    media: str  # image | video
    thumb_url: str | None = None  # for the relevance check (or a local path)
    download_url: str | None = None
    asset_id: str | None = None  # already stored
    source_id: str | None = None
    page_url: str | None = None
    author: str | None = None
    author_url: str | None = None
    licence: str = ""
    licence_url: str | None = None
    attribution: str | None = None
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    query: str | None = None
    label: str | None = None
    extra: dict = field(default_factory=dict)

    def public(self) -> dict:
        data = asdict(self)
        data.pop("extra", None)
        return data


class RateLimit:
    """At most `count` requests per `seconds` in this process (shared by all edits)."""

    def __init__(self, count: int, seconds: float, clock=time.monotonic):
        self.count, self.seconds, self.clock = count, seconds, clock
        self.calls: deque = deque()
        self.lock = threading.Lock()
        self.blocked_until = 0.0

    def take(self) -> None:
        with self.lock:
            now = self.clock()
            if now < self.blocked_until:
                raise SourceUnavailable("rate limited")
            while self.calls and now - self.calls[0] >= self.seconds:
                self.calls.popleft()
            if len(self.calls) >= self.count:
                raise SourceUnavailable("request budget for this period is used up")
            self.calls.append(now)

    def block(self, seconds: float) -> None:
        with self.lock:
            self.blocked_until = max(self.blocked_until, self.clock() + seconds)


PEXELS_LIMIT = RateLimit(190, 3600)  # stay under 200/hour
PIXABAY_LIMIT = RateLimit(90, 60)  # stay under 100/minute


def get_json(client, limit: RateLimit, url: str, **kwargs) -> dict:
    limit.take()
    try:
        response = client.get(url, timeout=TIMEOUT, **kwargs)
    except httpx.HTTPError as exc:
        raise SourceUnavailable(f"request failed: {exc}") from exc
    if response.status_code == 429:
        limit.block(float(response.headers.get("Retry-After") or 60))
        raise SourceUnavailable("rate limited (HTTP 429)")
    if response.status_code in (401, 403):
        raise SourceUnavailable("the API key was refused")
    if response.status_code >= 400:
        raise SourceUnavailable(f"HTTP {response.status_code}")
    return response.json()


class SearchCache:
    """Search responses kept for 24 hours (Pixabay requires it; it spares quota too)."""

    def __init__(self, folder: Path, clock=time.time):
        self.folder, self.clock = folder, clock

    def path(self, key: dict) -> Path:
        digest = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
        return self.folder / f"{digest}.json"

    def get(self, key: dict):
        path = self.path(key)
        if path.is_file() and self.clock() - path.stat().st_mtime < SEARCH_CACHE_SECONDS:
            return json.loads(path.read_text())
        return None

    def put(self, key: dict, value) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        self.path(key).write_text(json.dumps(value))


# ---------- 1. the campaign's own assets ----------


def words_of(text: str | None) -> set[str]:
    return {
        w
        for w in "".join(c.lower() if c.isalnum() else " " for c in text or "").split()
        if len(w) > 2
    }


def campaign_assets(db, user_id: str, campaign_id: str | None) -> list[dict]:
    """A snapshot of a campaign's uploaded assets (so no session is held while searching)."""
    if not campaign_id:
        return []
    rows = db.scalars(
        select(EditAssetRecord).where(
            EditAssetRecord.user_id == user_id,
            EditAssetRecord.campaign_id == campaign_id,
            EditAssetRecord.source == "campaign",
        )
    )
    return [
        {
            "id": a.id,
            "label": a.label,
            "media": a.media,
            "licence": a.licence,
            "stored_name": a.stored_name,
            "thumb_name": a.thumb_name,
            "width": a.width,
            "height": a.height,
            "duration": a.duration,
        }
        for a in rows
    ]


class CampaignAssets:
    name = "campaign"

    def __init__(self, assets: list[dict], folder: Path):
        self.assets, self.folder = assets, folder

    def search(self, moment: dict) -> list[Candidate]:
        """Assets whose label matches the moment (the planner names one), best first."""
        wanted = words_of(moment.get("asset_label")) | words_of(moment.get("query"))
        scored = []
        for asset in self.assets:
            overlap = len(wanted & words_of(asset["label"]))
            if overlap or (
                moment.get("asset_label") and moment.get("asset_label") == asset["label"]
            ):
                scored.append((overlap, asset))
        scored.sort(key=lambda pair: -pair[0])
        return [
            Candidate(
                source="campaign",
                kind="campaign",
                media=a["media"],
                asset_id=a["id"],
                thumb_url=str(self.folder / a["thumb_name"]) if a["thumb_name"] else None,
                licence=a["licence"],
                label=a["label"],
                width=a["width"],
                height=a["height"],
                duration=a["duration"],
                extra={"stored_name": a["stored_name"]},
            )
            for _, a in scored[:PER_SOURCE]
        ]


# ---------- 2. stock ----------


class Pexels:
    name = "pexels"
    meter = None  # called before each real API request (daily cap); may raise
    LICENCE = "Pexels License (free to use, modification allowed, no attribution required)"
    LICENCE_URL = "https://www.pexels.com/license/"

    def __init__(
        self, api_key: str, client=None, cache: SearchCache | None = None, limit=PEXELS_LIMIT
    ):
        if not api_key:
            raise SourceUnavailable("PEXELS_API_KEY isn't set")
        self.client = client or httpx.Client()
        self.headers = {"Authorization": api_key}
        self.cache, self.limit = cache, limit

    def search(self, moment: dict) -> list[Candidate]:
        query, media = moment["query"], moment.get("media", "video")
        key = {"source": "pexels", "q": query, "media": media}
        data = self.cache.get(key) if self.cache else None
        if data is None:
            url = (
                "https://api.pexels.com/v1/videos/search"
                if media == "video"
                else "https://api.pexels.com/v1/search"
            )
            params = {"query": query, "orientation": "portrait", "per_page": PER_SOURCE * 2}
            if self.meter:
                self.meter()
            data = get_json(self.client, self.limit, url, params=params, headers=self.headers)
            if self.cache:
                self.cache.put(key, data)
        found = []
        for item in (data.get("videos") if media == "video" else data.get("photos")) or []:
            if media == "video":
                files = [
                    f
                    for f in item.get("video_files", [])
                    if f.get("file_type") == "video/mp4" and f.get("link")
                ]
                files = [f for f in files if (f.get("height") or 0) <= 1920] or files
                if not files:
                    continue
                best = max(files, key=lambda f: f.get("height") or 0)
                author = (item.get("user") or {}).get("name")
                author_url = (item.get("user") or {}).get("url")
                candidate = Candidate(
                    source="pexels", kind="stock", media="video",
                    thumb_url=item.get("image"), download_url=best["link"],
                    width=best.get("width"), height=best.get("height"), duration=item.get("duration"),
                )  # fmt: skip
            else:
                src = item.get("src") or {}
                author, author_url = item.get("photographer"), item.get("photographer_url")
                candidate = Candidate(
                    source="pexels", kind="stock", media="image",
                    thumb_url=src.get("medium") or src.get("small"),
                    download_url=src.get("portrait") or src.get("large2x") or src.get("large"),
                    width=item.get("width"), height=item.get("height"),
                )  # fmt: skip
            candidate.source_id = str(item.get("id"))
            candidate.page_url = item.get("url")
            candidate.author, candidate.author_url = author, author_url
            candidate.licence, candidate.licence_url = self.LICENCE, self.LICENCE_URL
            what = "Video" if media == "video" else "Photo"
            candidate.attribution = f"{what} by {author or 'a Pexels contributor'} on Pexels"
            candidate.query = query
            found.append(candidate)
            if len(found) >= PER_SOURCE:
                break
        return found


class Pixabay:
    name = "pixabay"
    meter = None
    LICENCE = "Pixabay Content License (free for commercial use, no attribution required)"
    LICENCE_URL = "https://pixabay.com/service/license-summary/"

    def __init__(
        self, api_key: str, client=None, cache: SearchCache | None = None, limit=PIXABAY_LIMIT
    ):
        if not api_key:
            raise SourceUnavailable("PIXABAY_API_KEY isn't set")
        self.client, self.key = client or httpx.Client(), api_key
        self.cache, self.limit = cache, limit

    def search(self, moment: dict) -> list[Candidate]:
        query, media = moment["query"][:100], moment.get("media", "video")
        key = {"source": "pixabay", "q": query, "media": media}
        data = self.cache.get(key) if self.cache else None
        if data is None:
            params = {
                "key": self.key,
                "q": query,
                "safesearch": "true",
                "per_page": max(3, PER_SOURCE * 2),
            }
            if media == "video":
                url = "https://pixabay.com/api/videos/"
            else:
                url = "https://pixabay.com/api/"
                params |= {"image_type": "photo", "orientation": "vertical"}
            if self.meter:
                self.meter()
            data = get_json(self.client, self.limit, url, params=params)
            if self.cache:
                self.cache.put(key, data)
        found = []
        for item in data.get("hits") or []:
            if media == "video":
                videos = item.get("videos") or {}
                pick = videos.get("medium") or videos.get("small") or {}
                if not pick.get("url"):
                    continue
                candidate = Candidate(
                    source="pixabay", kind="stock", media="video",
                    thumb_url=pick.get("thumbnail"), download_url=pick["url"],
                    width=pick.get("width"), height=pick.get("height"), duration=item.get("duration"),
                )  # fmt: skip
            else:
                candidate = Candidate(
                    source="pixabay", kind="stock", media="image",
                    thumb_url=item.get("webformatURL"), download_url=item.get("largeImageURL"),
                    width=item.get("imageWidth"), height=item.get("imageHeight"),
                )  # fmt: skip
            candidate.source_id = str(item.get("id"))
            candidate.page_url = item.get("pageURL")
            candidate.author = item.get("user")
            if item.get("user") and item.get("user_id"):
                candidate.author_url = (
                    f"https://pixabay.com/users/{item['user']}-{item['user_id']}/"
                )
            candidate.licence, candidate.licence_url = self.LICENCE, self.LICENCE_URL
            candidate.attribution = f"by {item.get('user') or 'a contributor'} via Pixabay"
            candidate.query = query
            found.append(candidate)
            if len(found) >= PER_SOURCE:
                break
        return found


def download(client, candidate: Candidate, folder: Path) -> Path:
    """Fetch the chosen file to `folder` (size-capped); raises SourceUnavailable."""
    path = folder / ("download" + (".mp4" if candidate.media == "video" else ".jpg"))
    try:
        with client.stream(
            "GET", candidate.download_url, timeout=120, follow_redirects=True
        ) as response:
            if response.status_code >= 400:
                raise SourceUnavailable(f"download failed: HTTP {response.status_code}")
            size = 0
            with path.open("wb") as handle:
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > MAX_DOWNLOAD:
                        raise SourceUnavailable("the file is too large")
                    handle.write(chunk)
            content_type = response.headers.get("content-type", "").split(";")[0].strip()
    except httpx.HTTPError as exc:
        raise SourceUnavailable(f"download failed: {exc}") from exc
    candidate.extra["content_type"] = content_type or (
        "video/mp4" if candidate.media == "video" else "image/jpeg"
    )
    return path


# ---------- 3. AI images ----------


class HFImageProvider:
    """Text-to-image through Hugging Face Inference (huggingface_hub, HF_TOKEN)."""

    id, label = "hf", "Hugging Face Inference"

    def __init__(self, settings, client=None):
        self.settings = settings
        if client is None:
            try:
                from huggingface_hub import InferenceClient
            except ImportError as exc:
                raise SourceUnavailable("Install huggingface_hub (uv sync --extra hf)") from exc
            client = InferenceClient(timeout=120)
        self.client = client

    @property
    def model(self) -> str:
        return self.settings.hf_image_model

    def generate(self, prompt: str, seed: int, destination: Path) -> None:
        image = self.client.text_to_image(
            prompt, model=self.model, width=768, height=1344, seed=seed
        )
        image.convert("RGB").save(destination, "JPEG", quality=92)


AI_SUFFIX = (
    " Vertical 9:16 photo, realistic, clean background. No text, letters, logos, "
    "watermarks or brand names. No real or famous people."
)


class AIImages:
    name = "ai"

    def __init__(self, settings):
        choice = settings.smartedit_image_provider
        if choice == "none":
            raise SourceUnavailable("AI images are turned off")
        if choice == "hf":
            self.provider = HFImageProvider(settings)
            self.source, self.licence = (
                "hf",
                f"AI-generated with {settings.hf_image_model} (Hugging Face Inference)",
            )
        else:
            from ..story.images import PROVIDERS

            if choice not in PROVIDERS:
                raise SourceUnavailable(f"Unknown image provider {choice!r}")
            self.provider = PROVIDERS[choice](settings)
            reason = self.provider.unavailable_reason()
            if reason:
                raise SourceUnavailable(reason)
            self.source = "flux" if choice == "flux" else choice
            model = getattr(self.provider, "model", "") or choice
            self.licence = f"AI-generated with {model}"

    def generate(self, moment: dict, folder: Path) -> Candidate:
        prompt = (moment.get("prompt") or moment["query"]).strip()[:400] + AI_SUFFIX
        seed = int(hashlib.sha256(prompt.encode()).hexdigest()[:8], 16)
        path = folder / "generated.jpg"
        started = time.monotonic()
        try:
            self.provider.generate(prompt, seed, path)
        except Exception as exc:
            raise SourceUnavailable(f"image generation failed: {exc}") from exc
        logger.info("Generated a B-roll image in %.1fs", time.monotonic() - started)
        return Candidate(
            source=self.source,
            kind="ai",
            media="image",
            thumb_url=str(path),
            licence=self.licence,
            attribution="AI-generated image",
            query=prompt,
            extra={
                "path": path,
                "content_type": "image/jpeg",
                "cost": getattr(self.provider, "cost_per_image", 0.0),
            },
        )


def temp_folder() -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix="broll-")
