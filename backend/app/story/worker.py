"""Background Story Mode jobs, run inside the processing worker: voice and render.

A story waiting with status "voicing" or "rendering" is claimed with a lease (so a
crashed worker's job is picked up again) and its result is saved only if the
request is still current: a newer request or a deleted story discards it.

A finished render becomes an ordinary RenderRecord on a hidden "story" project, so
downloads, SRT/ASS exports, retention and Review & publish work unchanged.
"""

import logging
import re
import shutil
import time
import uuid
from pathlib import Path

from sqlalchemy import delete, or_, select

from ..db_models import (
    ProjectRecord,
    RenderRecord,
    StoryRecord,
    UserRecord,
    WorkerHeartbeatRecord,
)
from ..errors import ApiError
from ..renderer import RendererUnavailable, RenderFailed, ffmpeg_path
from ..social.db_models import RenderContext
from ..store import DAY, oid
from . import cache, music
from .audio import AudioFailed
from .images import ImageFailed, ImageUnavailable, build_image_providers
from .pipeline import assemble, preview_all, preview_clip
from .production import (
    NeedsVoice,
    Production,
    all_inputs,
    loop_picture,
    preview_inputs,
    saved_render,
)
from .scenes import scenes_of
from .titlecard import story_captions
from .tts import TTSFailed, TTSUnavailable, build_providers
from .visuals import resolve
from .voice import VoiceRequest, generate_voice, scene_key

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
PRUNE_EVERY_SECONDS = 3600
HEARTBEAT_SECONDS = 10
# A queued job with no worker seen this recently is reported as stalled.
STALE_WORKER_SECONDS = 60
LEASE_SECONDS = 300
RETRY_SECONDS = 30  # times the attempt number, when the provider is unavailable
# Status while a job runs -> the document key holding its request. "previewing" runs
# the queued scene previews in document["tasks"]; it doesn't lock the story for edits.
JOBS = {"voicing": "voiceRequest", "rendering": "renderRequest", "previewing": "tasks"}
TASKS = "tasks"  # the request id of a previewing job


class Abandoned(Exception):
    """The story stopped belonging to this worker (new request, deleted, lease lost)."""


def story_dir(media_dir: Path, story_id: str) -> Path:
    return (Path(media_dir) / "stories" / story_id).resolve()


def remove_story_files(media_dir: Path, story_id: str):
    root = (Path(media_dir) / "stories").resolve()
    path = story_dir(media_dir, story_id)
    if path.parent == root and path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def add_cost(usage: dict, step: str, entry: dict) -> dict:
    """Record a step's latest usage and add its cost to the story's running total."""
    total = usage.get("totalCostUsd", 0.0) + (entry.get("costUsd") or 0.0)
    return {**usage, step: entry, "totalCostUsd": round(total, 6)}


def render_filename(title: str) -> str:
    base = re.sub(r"[^a-zA-Z0-9_-]+", "-", title).strip("-").lower()[:60].strip("-")
    return f"story-{base or 'short'}-1080p.mp4"


def story_project(db, record: StoryRecord, settings, now: int) -> ProjectRecord:
    """The hidden project that owns this story's renders (created on first render)."""
    project = db.get(ProjectRecord, record.document.get("projectId") or "")
    if project and project.status != "deleted" and project.userId == record.userId:
        project.name = record.title
        return project
    project = ProjectRecord(
        id=oid("prj"),
        userId=record.userId,
        name=record.title,
        sourceType="story",
        status="ready",
        sourceReady=True,
        durationSec=0,
        width=1080,
        height=1920,
        fps=30,
        sizeBytes=0,
        language="en",
        goal=None,
        instruction="",
        avoid=[],
        createdAt=now,
        suggestionCount=0,
        renderCount=0,
        sourceExpiresAt=None,
        sourceExpired=False,
        analysisExpiresAt=None,
        historyExpiresAt=now + settings.history_retention_days * DAY,
        clipsStale=False,
    )
    db.add(project)
    db.flush()
    record.document = {**record.document, "projectId": project.id}
    return project


def resume_tasks(record: StoryRecord):
    """After a voice or render job, run the scene previews queued meanwhile."""
    if record.document.get("tasks") and record.status not in JOBS:
        record.document = {**record.document, "restStatus": record.status}
        record.status = "previewing"
        record.attempts = 0


class StoryWorker:
    def __init__(
        self,
        database,
        settings,
        clock=time.time,
        providers=None,
        transcriber=None,
        image_providers=None,
    ):
        self.database, self.settings, self.clock = database, settings, clock
        self._providers = providers
        self._image_providers = image_providers
        self._transcriber = transcriber
        self.owner = oid("sworker")[:40]
        self.pruned_at = None
        self.started_at = None
        self.beat_at = None

    @property
    def providers(self):
        if self._providers is None:
            self._providers = build_providers(self.settings)
        return self._providers

    @property
    def image_providers(self):
        if self._image_providers is None:
            self._image_providers = build_image_providers(self.settings)
        return self._image_providers

    def transcriber(self):
        """Whisper for providers without timestamps, loaded only if ever needed."""
        if self._transcriber is None:
            from ..transcription import build_transcriber

            self._transcriber = build_transcriber(self.settings)
        return self._transcriber

    def now(self) -> int:
        return int(self.clock() * 1000)

    def claim(self):
        now = self.now()
        with self.database.transaction() as db:
            record = db.scalar(
                select(StoryRecord)
                .where(
                    StoryRecord.status.in_(JOBS),
                    or_(StoryRecord.leaseUntil.is_(None), StoryRecord.leaseUntil <= now),
                )
                .order_by(StoryRecord.updatedAt, StoryRecord.id)
                .limit(1)
            )
            if record is None:
                return None
            record.leaseOwner = self.owner
            record.leaseUntil = now + LEASE_SECONDS * 1000
            record.attempts = (record.attempts or 0) + 1
            if record.status == "previewing":
                return record.id, record.status, TASKS, record.attempts
            request = record.document[JOBS[record.status]]
            return record.id, record.status, request["id"], record.attempts

    def owned(self, db, story_id: str, status: str, request_id: str) -> StoryRecord:
        record = db.get(StoryRecord, story_id)
        user = db.get(UserRecord, record.userId) if record else None
        if (
            record is None
            or record.status != status
            or record.leaseOwner != self.owner
            or (
                request_id != TASKS
                and (record.document.get(JOBS[status]) or {}).get("id") != request_id
            )
            or user is None
            or not user.active
        ):
            raise Abandoned
        return record

    def prune_cache(self):
        """At most hourly, while idle: drop story cache entries nobody has used lately."""
        now = self.clock()
        if self.pruned_at is not None and now - self.pruned_at < PRUNE_EVERY_SECONDS:
            return
        self.pruned_at = now
        cache.prune(self.settings.media_dir, self.settings.story_cache_days, now)

    def beat(self):
        """Record that this worker is alive (at most every HEARTBEAT_SECONDS)."""
        now = self.now()
        if self.beat_at is not None and now - self.beat_at < HEARTBEAT_SECONDS * 1000:
            return
        self.beat_at = now
        self.started_at = self.started_at or now
        with self.database.transaction() as db:
            record = db.get(WorkerHeartbeatRecord, self.owner)
            if record:
                record.seenAt = now
            else:
                db.add(WorkerHeartbeatRecord(owner=self.owner, startedAt=now, seenAt=now))
            db.execute(
                delete(WorkerHeartbeatRecord).where(WorkerHeartbeatRecord.seenAt < now - 86_400_000)
            )

    def run_once(self) -> bool:
        self.beat()
        claimed = self.claim()
        if not claimed:
            self.prune_cache()
            return False
        story_id, status, request_id, attempt = claimed
        job = (story_id, status, request_id)
        try:
            if attempt > MAX_ATTEMPTS:
                self.fail(job, "STORY_JOB_FAILED", "This kept failing. Try again later.")
            elif status == "voicing":
                self.voice(job, attempt)
            elif status == "previewing":
                self.previews(job)
            else:
                self.render(job, attempt)
        except Abandoned:
            logger.info("Story %s %s request was replaced or deleted; discarded", story_id, status)
        except Exception:
            logger.exception("Unexpected error in %s for story %s", status, story_id)
            message = "Something went wrong. Try again."
            try:
                if status == "previewing":
                    # Record it on the task, and let the next loop carry on with the rest.
                    error = {"code": "PREVIEW_FAILED", "message": message}
                    self.drop_task(job, error, release=True)
                else:
                    code = "VOICE_FAILED" if status == "voicing" else "RENDER_FAILED"
                    self.fail(job, code, message)
            except Abandoned:
                pass
        return True

    def progress(self, job, value: float):
        with self.database.transaction() as db:
            record = self.owned(db, *job)
            record.progress = round(value, 3)
            record.leaseUntil = self.now() + LEASE_SECONDS * 1000

    def retry_later(self, job, attempt: int):
        with self.database.transaction() as db:
            record = self.owned(db, *job)
            record.leaseOwner = None
            record.leaseUntil = self.now() + RETRY_SECONDS * attempt * 1000

    def complete(self, job, status: str, changes: dict):
        """Save a job's outcome: document changes, new status, lease released."""
        with self.database.transaction() as db:
            record = self.owned(db, *job)
            record.document = {**record.document, **changes}
            record.status = status
            record.leaseOwner = record.leaseUntil = None
            record.progress = None
            record.revision += 1
            record.updatedAt = self.now()
            resume_tasks(record)
            return record

    def fail(self, job, code: str, message: str):
        error_key = "voiceError" if job[1] == "voicing" else "renderError"
        failed = "voice_failed" if job[1] == "voicing" else "render_failed"
        logger.warning("Story %s %s failed: %s %s", job[0], job[1], code, message)
        self.complete(job, failed, {error_key: {"code": code, "message": message}})

    # ---------- voice ----------

    def voice(self, job, attempt: int):
        story_id, _status, request_id = job
        with self.database.sessions() as db:
            document = self.owned(db, *job).document
        voice_request = document["voiceRequest"]
        provider = self.providers.get(voice_request["provider"])
        request = VoiceRequest(
            voice_request["provider"], voice_request["voice"], voice_request["speed"]
        )
        destination = story_dir(self.settings.media_dir, story_id) / f"voice-{request_id}.wav"
        try:
            if provider is None:
                raise TTSFailed(f"Unknown voice provider {voice_request['provider']!r}.")
            result = generate_voice(
                document["script"],
                request,
                provider,
                self.settings,
                ffmpeg_path(self.settings.ffmpeg_binary),
                destination,
                on_progress=lambda value: self.progress(job, value),
                transcriber_factory=self.transcriber,
            )
        except TTSUnavailable as exc:
            logger.warning("Story %s voice attempt %d: %s", story_id, attempt, exc)
            if attempt >= MAX_ATTEMPTS:
                return self.fail(job, "VOICE_UNAVAILABLE", str(exc))
            return self.retry_later(job, attempt)
        except (TTSFailed, AudioFailed, RendererUnavailable) as exc:
            destination.unlink(missing_ok=True)
            return self.fail(job, "VOICE_FAILED", str(exc))
        result.update(
            file=destination.name, requestId=request_id, scriptDigest=voice_request["scriptDigest"]
        )
        spoken = {
            str(scene["id"]): cache.digest(
                scene_key(provider, request, scene["narration"], scene.get("take", 0))
            )
            for scene in document["script"]["scenes"]
        }
        previous = (document.get("voice") or {}).get("file")
        usage = add_cost(
            document.get("usage") or {},
            "voice",
            {key: result[key] for key in ("seconds", "characters", "billedCharacters", "costUsd")},
        )
        try:
            self.complete(
                job,
                "voiced",
                {
                    "voice": result,
                    "timings": result["scenes"],
                    "voiceError": None,
                    "usage": usage,
                    "sceneVoices": {**(document.get("sceneVoices") or {}), **spoken},
                },
            )
        except Abandoned:
            destination.unlink(missing_ok=True)
            raise
        if previous and previous != destination.name:
            (story_dir(self.settings.media_dir, story_id) / previous).unlink(missing_ok=True)

    # ---------- scenes: shared by previews and the final render ----------

    def production(self, document, story_id, settings, ffmpeg, loop) -> "Production":
        """Raises ApiError when the chosen AI picture engine can't be used."""
        image_provider = None
        if settings["background"].get("kind") == "ai":
            image_provider = self.image_providers.get(settings["background"].get("id"))
            reason = (
                image_provider.unavailable_reason()
                if image_provider
                else "That image engine is not set up."
            )
            if reason:
                raise ApiError("BACKGROUND_UNAVAILABLE", reason, 409)
        return Production(
            settings=self.settings,
            ffmpeg=ffmpeg,
            story_id=story_id,
            document=document,
            providers=self.providers,
            caption_preset=settings["captionPreset"],
            captions=settings["captions"],
            image_provider=image_provider,
            loop=loop_picture(loop) if loop else None,
            transcriber_factory=self.transcriber,
        )

    def background(self, db, user_id, settings, ffmpeg):
        """The looping background (None for AI pictures); ApiError if it is gone."""
        if settings["background"].get("kind") == "ai":
            return None
        return resolve(db, self.settings, user_id, settings["background"], ffmpeg)

    # ---------- render ----------

    def render(self, job, attempt: int = 1):
        story_id = job[0]
        ffmpeg = ffmpeg_path(self.settings.ffmpeg_binary, need_subtitles=True)
        problem, loop = None, None
        with self.database.sessions() as db:
            record = self.owned(db, *job)
            document, user_id, title = record.document, record.userId, record.title
            settings = document["renderRequest"]
            try:
                loop = self.background(db, user_id, settings, ffmpeg)
            except ApiError as exc:
                problem = exc
        if problem:  # failed outside the read session: never write while it is open
            return self.fail(job, problem.code, problem.message)
        track = None
        if settings.get("music"):
            track = music.resolve(self.settings, settings["music"])
            if track is None:
                return self.fail(
                    job, "MUSIC_UNAVAILABLE", "That music track is no longer available."
                )
        script = document["script"]
        started = time.monotonic()
        try:
            production = self.production(document, story_id, settings, ffmpeg, loop)
            scenes = scenes_of(document)
            enabled = [scene for scene in scenes if scene["enabled"]]
            plans = []
            for index, scene in enumerate(enabled):
                plans.append(production.plan(scene, scenes, settings.get("voiceStale", False)))
                # Speech and pictures are most of the work; joining is the last 20%.
                self.progress(job, 0.8 * (index + 1) / len(enabled))
        except NeedsVoice:
            return self.fail(
                job,
                "VOICE_STALE",
                "Some scenes changed since their voice was made. Generate the voice again.",
            )
        except ApiError as exc:
            return self.fail(job, exc.code, exc.message)
        except (TTSUnavailable, ImageUnavailable) as exc:
            logger.warning("Story %s render attempt %d: %s", story_id, attempt, exc)
            if attempt >= MAX_ATTEMPTS:
                code = (
                    "VOICE_UNAVAILABLE" if isinstance(exc, TTSUnavailable) else "IMAGES_UNAVAILABLE"
                )
                return self.fail(job, code, str(exc))
            return self.retry_later(job, attempt)
        except (TTSFailed, AudioFailed) as exc:
            return self.fail(job, "VOICE_FAILED", str(exc))
        except ImageFailed as exc:
            return self.fail(job, "IMAGE_FAILED", str(exc))
        prepared = time.monotonic() - started
        card = (
            {"title": script["title"], "hook": script["hook"]}.get(settings["titleCard"])
            if settings["captions"]
            else None
        )
        render_id = "rnd_" + uuid.uuid4().hex
        root = (self.settings.media_dir / "renders").resolve()
        root.mkdir(parents=True, exist_ok=True)
        temporary, destination = root / f"{render_id}.tmp.mp4", root / f"{render_id}.mp4"
        try:
            assembly = assemble(
                self.settings,
                ffmpeg,
                plans,
                temporary,
                title=card,
                music=track,
                on_progress=lambda value: self.progress(job, 0.8 + 0.2 * value),
            )
            temporary.replace(destination)
        except (RenderFailed, RendererUnavailable, AudioFailed) as exc:
            temporary.unlink(missing_ok=True)
            return self.fail(job, "RENDER_FAILED", str(exc) or "The video could not be rendered.")
        snapshot = None
        if settings["captions"] and assembly.words:
            _ass, snapshot, _preset = story_captions(
                assembly.words, assembly.duration, settings["captionPreset"]
            )
        result = {
            "durationSec": assembly.duration,
            "captions": snapshot,
            "seconds": assembly.seconds,
        }
        images = None
        if production.image_provider:
            drawn = [entry for entry in production.images if not entry["cached"]]
            images = {
                "provider": production.image_provider.id,
                "model": production.image_provider.model,
                "variant": document.get("imageVariant", 0),
                "scenes": production.images,
                "drawn": len(drawn),
                "costUsd": round(len(drawn) * production.image_provider.cost_per_image, 6),
                "seconds": round(sum(entry["seconds"] for entry in production.images), 3),
            }
        extra = {
            "sceneVoices": {
                **(document.get("sceneVoices") or {}),
                **{str(k): v for k, v in production.spoken.items()},
            },
            "lastAssembly": {"rendered": assembly.rendered, "cached": assembly.cached},
        }
        voice_usage = None
        if production.characters:
            voice_usage = {
                "seconds": round(prepared, 3),
                "characters": production.characters,
                "billedCharacters": production.characters,
                "costUsd": round(production.cost, 6),
            }
        try:
            self.save_render(
                job,
                render_id,
                destination,
                result,
                title,
                script,
                document,
                images,
                extra=extra,
                voice_usage=voice_usage,
            )
        except Abandoned:
            destination.unlink(missing_ok=True)
            raise

    # ---------- previews ----------

    def previews(self, job):
        """Run the queued scene previews one by one until none are left."""
        story_id = job[0]
        ffmpeg = ffmpeg_path(self.settings.ffmpeg_binary, need_subtitles=True)
        while True:
            problem, loop = None, None
            with self.database.sessions() as db:
                record = self.owned(db, *job)
                document, user_id = record.document, record.userId
                tasks = document.get("tasks") or []
                settings = saved_render(document)
                if tasks:
                    try:
                        loop = self.background(db, user_id, settings, ffmpeg)
                    except ApiError as exc:
                        problem = exc
            if not tasks:
                return self.finish_tasks(job)
            task = tasks[0]
            if problem:
                self.drop_task(job, {"code": problem.code, "message": problem.message}, task)
                continue
            try:
                production = self.production(document, story_id, settings, ffmpeg, loop)
                changes = self.run_task(production, task, ffmpeg)
            except (ApiError, NeedsVoice) as exc:
                code, message = getattr(exc, "code", "PREVIEW_FAILED"), str(exc)
                if isinstance(exc, ApiError):
                    message = exc.message
                self.drop_task(job, {"code": code, "message": message}, task)
                continue
            except (TTSUnavailable, ImageUnavailable, TTSFailed, AudioFailed, ImageFailed) as exc:
                self.drop_task(job, {"code": "PREVIEW_FAILED", "message": str(exc)}, task)
                continue
            except (RenderFailed, RendererUnavailable) as exc:
                message = str(exc) or "The preview could not be rendered."
                self.drop_task(job, {"code": "PREVIEW_FAILED", "message": message}, task)
                continue
            self.drop_task(job, None, task, changes, production)

    def run_task(self, production: "Production", task: dict, ffmpeg: str) -> dict:
        """Render one preview task; returns the document changes recording it."""
        document = production.document
        scenes = scenes_of(document)
        if task["kind"] == "scene":
            scene = next((s for s in scenes if s["id"] == task["sceneId"]), None)
            if scene is None:
                return {}
            plan = production.plan(scene, scenes, True)
            path, _hit = preview_clip(self.settings, ffmpeg, plan)
            return {
                "scenePreviews": {
                    str(scene["id"]): {"inputs": preview_inputs(document, scene), "file": path.stem}
                }
            }
        clips = []
        for scene in [s for s in scenes if s["enabled"]]:
            plan = production.plan(scene, scenes, True)
            clips.append(preview_clip(self.settings, ffmpeg, plan)[0])
        path = preview_all(self.settings, ffmpeg, clips)
        return {"allPreview": {"inputs": all_inputs(document), "file": path.stem}}

    def drop_task(self, job, error, task=None, changes=None, production=None, release=False):
        """Remove a finished (or failed) task and record its outcome. Never changes the
        story's revision: edits saved meanwhile stay valid."""
        with self.database.transaction() as db:
            record = self.owned(db, *job)
            document = dict(record.document)
            tasks = document.get("tasks") or []
            task = task or (tasks[0] if tasks else None)
            document["tasks"] = [t for t in tasks if not task or t["id"] != task["id"]]
            errors = dict(document.get("taskErrors") or {})
            target = str(task["sceneId"]) if task and task["kind"] == "scene" else "all"
            if error:
                errors[target] = error
                logger.warning("Story %s preview %s failed: %s", job[0], target, error["message"])
            else:
                errors.pop(target, None)
            document["taskErrors"] = errors
            for key, value in (changes or {}).items():
                document[key] = {**(document.get(key) or {}), **value}
            if production:
                document["sceneVoices"] = {
                    **(document.get("sceneVoices") or {}),
                    **{str(k): v for k, v in production.spoken.items()},
                }
                pictures = dict(document.get("scenePictures") or {})
                for entry in production.images:
                    pictures[str(entry["id"])] = entry["key"]
                document["scenePictures"] = pictures
            record.document = document
            if release:
                record.leaseOwner = record.leaseUntil = None
            else:
                record.leaseUntil = self.now() + LEASE_SECONDS * 1000
            record.updatedAt = self.now()

    def finish_tasks(self, job):
        with self.database.transaction() as db:
            record = self.owned(db, *job)
            document = dict(record.document)
            record.status = document.pop("restStatus", None) or "draft"
            record.document = document
            record.leaseOwner = record.leaseUntil = None
            record.progress = None
            record.attempts = 0
            record.updatedAt = self.now()

    def save_render(
        self,
        job,
        render_id,
        destination,
        result,
        title,
        script,
        document,
        images=None,
        extra=None,
        voice_usage=None,
    ):
        now = self.now()
        with self.database.transaction() as db:
            record = self.owned(db, *job)
            project = story_project(db, record, self.settings, now)
            project.durationSec = result["durationSec"]
            project.renderCount += 1
            settings = record.document["renderRequest"]
            db.add(
                RenderRecord(
                    id=render_id,
                    projectId=project.id,
                    userId=record.userId,
                    clipId=record.id,
                    storedName=destination.name,
                    fileName=render_filename(title),
                    resolution=1080,
                    durationSec=result["durationSec"],
                    sizeBytes=destination.stat().st_size,
                    createdAt=now,
                    expiresAt=now + self.settings.render_retention_days * DAY,
                    framing="crop",
                    captions=result["captions"],
                )
            )
            db.flush()
            # The narration is the creator's own script: publishing copy can use it as-is.
            db.add(
                RenderContext(
                    render_id=render_id,
                    context={
                        "clip_transcript": " ".join(s["narration"] for s in script["scenes"]),
                        "hook": script["hook"],
                        "source_title": title,
                        "creator_instruction": document["request"].get("topic") or "",
                        "goal": None,
                        "language": "en",
                        "transcript_verified": True,
                    },
                )
            )
            usage = add_cost(
                record.document.get("usage") or {},
                "render",
                {"seconds": result["seconds"], "costUsd": 0.0},
            )
            if images:
                usage = add_cost(
                    usage, "images", {key: images[key] for key in ("seconds", "drawn", "costUsd")}
                )
            if voice_usage:
                usage = add_cost(usage, "voice", voice_usage)
            record.document = {
                **record.document,
                "background": settings["background"],
                "music": {"name": settings["music"]} if settings.get("music") else None,
                "style": {
                    "captionPreset": settings["captionPreset"],
                    "captions": settings["captions"],
                    "titleCard": settings["titleCard"],
                },
                "lastRenderId": render_id,
                **({"images": images} if images else {}),
                "renderError": None,
                "usage": usage,
                **(extra or {}),
            }
            record.status = "rendered"
            record.leaseOwner = record.leaseUntil = None
            record.progress = None
            record.revision += 1
            record.updatedAt = now
            resume_tasks(record)
