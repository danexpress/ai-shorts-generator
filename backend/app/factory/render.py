"""The render pool: queued variants rendered in parallel by a backend.

Each variant is claimed with a lease, rendered outside any database transaction (FFmpeg
can take a while), then saved as a normal render with its fingerprint, and its time and
cost recorded. Clips that would break their campaign's brief are refused before
rendering, exactly like the render route.
"""

import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import or_, select

from ..campaigns.service import CampaignService, require_render_compliance
from ..captions.formats import HOOK_SECONDS, build_ass, with_disclosure, with_hook
from ..captions.presets import FONTS_DIR, get_preset
from ..captions.service import derive_chunks
from ..db_models import ProjectRecord, UploadRecord
from ..errors import ApiError
from ..ops import alert
from ..renderer import RendererUnavailable, RenderFailed
from ..rendering import record_render
from ..store import Store, oid
from .backends import RenderTask, build_backend
from .costs import record_cost
from .db_models import VariantRecord
from .guard import FAILURE_LIMIT, budget_open, pause_renders, renders_paused

logger = logging.getLogger(__name__)
LEASE_MS = 30 * 60_000
MAX_ATTEMPTS = 2


class RenderPool:
    def __init__(self, database, settings, clock=time.time, backend=None):
        self.database, self.settings, self.clock = database, settings, clock
        self.backend = backend or build_backend(settings)
        self.campaigns = CampaignService(database, settings, clock)
        self.owner = oid("rpool")[:40]
        self.failures, self.failures_lock = 0, threading.Lock()  # backend failures in a row

    def now(self):
        return int(self.clock() * 1000)

    def claim(self) -> str | None:
        now = self.now()
        with self.database.transaction() as db:
            if renders_paused(db, now):
                return None  # the failure breaker is open
            waiting = (
                VariantRecord.status.in_(("queued", "rendering")),
                or_(VariantRecord.lease_until.is_(None), VariantRecord.lease_until <= now),
                VariantRecord.attempts < MAX_ATTEMPTS,
            )
            blocked = []
            if self.backend.name != "local":  # paid compute: respect each creator's cap
                users = db.scalars(select(VariantRecord.user_id).where(*waiting).distinct())
                blocked = [u for u in users if budget_open(db, self.settings, u, now, "gpu")]
            variant = db.scalar(
                select(VariantRecord)
                .where(*waiting, VariantRecord.user_id.not_in(blocked))
                .order_by(VariantRecord.created_at, VariantRecord.number)
                .limit(1)
            )
            if variant is None:
                return None
            variant.status, variant.attempts = "rendering", variant.attempts + 1
            variant.lease_owner, variant.lease_until = self.owner, now + LEASE_MS
            variant.updated_at = now
            return variant.id

    def run(self, limit: int | None = None) -> int:
        """Render queued variants with RENDER_CONCURRENCY workers; returns how many ran.

        Each worker claims one variant at a time, so a long queue never holds leases on
        work that hasn't started."""
        lock, done = threading.Lock(), [0]

        def work():
            while True:
                with lock:
                    if limit is not None and done[0] >= limit:
                        return
                    variant_id = self.claim()
                    if variant_id is None:
                        return
                    done[0] += 1
                self.render_one(variant_id)

        workers = self.settings.render_concurrency
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for future in [pool.submit(work) for _ in range(workers)]:
                future.result()
        return done[0]

    def prepare(self, variant_id):
        with self.database.transaction() as db:
            variant = db.get(VariantRecord, variant_id)
            project = db.get(ProjectRecord, variant.project_id)
            if project is None or project.status == "deleted":
                raise ApiError("NOT_FOUND", "The source project was deleted.", 404)
            upload = db.scalar(select(UploadRecord).where(UploadRecord.projectId == project.id))
            root = (self.settings.media_dir / "sources").resolve()
            source = (root / upload.storedName).resolve() if upload and upload.storedName else None
            if source is None or source.parent != root or not source.is_file():
                raise ApiError("ASSET_EXPIRED", "The source video is no longer available.", 410)
            clip = {
                "id": variant.id,
                "start": variant.start,
                "end": variant.end,
                "duration": round(variant.end - variant.start, 3),
                "hook": variant.hook_text,
            }
            campaign = self.campaigns.campaign_for_project(db, project.id)
            burn = bool(campaign) and campaign.disclosure_placement in ("on_screen", "both")
            require_render_compliance(self.campaigns, db, project, clip, burn)
            transcript = Store(db, self.settings, self.clock).transcript(project)
            preset = get_preset(variant.caption_preset)
            chunks = derive_chunks(transcript, clip, keep_fillers=False)
            ass = build_ass(chunks, preset, clip["start"]) if chunks else None
            ass = with_hook(ass, variant.hook_text, min(HOOK_SECONDS, clip["duration"]), preset.id)
            disclosure = None
            if burn:
                end = round(min(campaign.disclosure_seconds, clip["duration"]), 3)
                disclosure = {"text": campaign.disclosure_text, "start": 0.0, "end": end}
                ass = with_disclosure(ass, campaign.disclosure_text, end, preset.id)
            captions = (
                {"preset": preset.id, "clipStart": clip["start"], "chunks": chunks}
                if chunks
                else None
            )
            return source, clip, ass, captions, disclosure, project.userId

    def render_one(self, variant_id) -> None:
        from ..smartedit.factory import edit_for_variant

        with self.database.transaction() as db:
            smart = edit_for_variant(db, variant_id) is not None
        if smart:
            return self.render_smart(variant_id)
        try:
            source, clip, ass, captions, disclosure, user_id = self.prepare(variant_id)
        except ApiError as exc:
            return self.fail(variant_id, exc.message, final=True)
        render_id = "rnd_" + uuid.uuid4().hex
        root = (self.settings.media_dir / "renders").resolve()
        root.mkdir(parents=True, exist_ok=True)
        destination = root / (render_id + ".mp4")
        task = RenderTask(
            source=source,
            destination=destination,
            start=clip["start"],
            duration=clip["duration"],
            resolution=1080,
            framing="crop",
            captions_ass=ass,
            fonts_dir=FONTS_DIR,
        )
        try:
            result = self.backend.render(task)
        except (RenderFailed, RendererUnavailable, OSError) as exc:
            destination.unlink(missing_ok=True)
            logger.warning("Variant %s failed to render: %s", variant_id, exc)
            self.backend_failed(str(exc) or type(exc).__name__)
            return self.fail(variant_id, str(exc) or "The render failed.")
        with self.failures_lock:
            self.failures = 0
        now = self.now()
        with self.database.transaction() as db:
            variant = db.get(VariantRecord, variant_id)
            project = db.get(ProjectRecord, variant.project_id) if variant else None
            if variant is None or project is None or variant.lease_owner != self.owner:
                destination.unlink(missing_ok=True)
                return None
            record_render(
                db,
                self.settings,
                render_id=render_id,
                project=project,
                user_id=user_id,
                clip=clip,
                destination=destination,
                resolution=1080,
                framing="crop",
                captions=captions,
                disclosure=disclosure,
                now=now,
                filename_suffix=f"-v{variant.number}",
            )
            project.renderCount += 1
            variant.status, variant.render_id = "rendered", render_id
            variant.backend, variant.render_seconds = self.backend.name, round(result.seconds, 2)
            variant.cost_usd, variant.error = result.cost_usd, None
            variant.lease_owner = variant.lease_until = None
            variant.updated_at = now
            record_cost(db, user_id, "render", result.kind, result.cost_usd, now, variant_id)
        return None

    def render_smart(self, variant_id) -> None:
        """A Smart Edit variant: render its EDL (final 1080x1920) on this machine."""
        from ..smartedit.compile import FINAL
        from ..smartedit.factory import edit_for_variant
        from ..smartedit.service import render_inputs

        try:
            with self.database.transaction() as db:
                variant = db.get(VariantRecord, variant_id)
                edit = edit_for_variant(db, variant_id)
                job = render_inputs(db, self.settings, self.campaigns, edit, edit.version, FINAL)
                number, version = variant.number, edit.version
        except ApiError as exc:
            return self.fail(variant_id, exc.message, final=True)
        render_id = "rnd_" + uuid.uuid4().hex
        root = (self.settings.media_dir / "renders").resolve()
        root.mkdir(parents=True, exist_ok=True)
        destination = root / (render_id + ".mp4")
        try:
            seconds, snapshot = job.render(self.settings, destination)
        except (RenderFailed, RendererUnavailable, OSError) as exc:
            destination.unlink(missing_ok=True)
            logger.warning("Smart Edit variant %s failed to render: %s", variant_id, exc)
            self.backend_failed(str(exc) or type(exc).__name__)
            return self.fail(variant_id, str(exc) or "The render failed.")
        with self.failures_lock:
            self.failures = 0
        now = self.now()
        with self.database.transaction() as db:
            variant = db.get(VariantRecord, variant_id)
            project = db.get(ProjectRecord, variant.project_id) if variant else None
            if variant is None or project is None or variant.lease_owner != self.owner:
                destination.unlink(missing_ok=True)
                return None
            job.record(db, self.settings, project, render_id, destination, snapshot, version, now,
                       suffix=f"-v{number}-smart")  # fmt: skip
            project.renderCount += 1
            variant.status, variant.render_id = "rendered", render_id
            variant.backend, variant.render_seconds = "local", round(seconds, 2)
            variant.cost_usd, variant.error = 0.0, None
            variant.lease_owner = variant.lease_until = None
            variant.updated_at = now
        return None

    def backend_failed(self, message) -> None:
        with self.failures_lock:
            self.failures += 1
            trip = self.failures >= FAILURE_LIMIT
            if trip:
                self.failures = 0
        if trip:
            with self.database.transaction() as db:
                pause_renders(db, self.now(), message)

    def fail(self, variant_id, message, final=False) -> None:
        with self.database.transaction() as db:
            variant = db.get(VariantRecord, variant_id)
            if variant is None:
                return
            retry = not final and variant.attempts < MAX_ATTEMPTS
            variant.status = "queued" if retry else "failed"
            if not retry and not final:  # out of retries (compliance refusals are expected)
                alert(
                    "Factory variant failed to render",
                    "error",
                    variant=variant_id,
                    user=variant.user_id,
                )
            variant.error = (message or "The render failed.")[:500]
            variant.lease_owner = variant.lease_until = None
            variant.updated_at = self.now()
