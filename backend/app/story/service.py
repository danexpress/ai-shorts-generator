"""Story projects: create from a topic or pasted story, edit and regenerate the script,
and request the voiceover (generated in the background by app/story/worker.py).

LLM calls run outside database transactions. Generated scripts are cached by content
hash (see cache.py), so asking again for the same script costs nothing.
"""

import hashlib
import logging
import re
import time
from pathlib import Path

from sqlalchemy import select

from ..ai_usage import charge_action, record_tokens
from ..captions.presets import PRESETS
from ..db_models import (
    JobRecord,
    ProjectRecord,
    RenderRecord,
    StoryRecord,
    WorkerHeartbeatRecord,
)
from ..errors import ApiError
from ..llm import InvalidOutput, LLMUnavailable
from ..llm_openai import build_llm
from ..renderer import ffmpeg_path
from ..social.accounts import rate_limit
from ..store import Store, oid
from . import cache, music, visuals
from .audio import AudioFailed
from .genres import GENRES
from .images import build_image_providers
from .pipeline import OUTRO
from .presets import style_presets, voice_presets
from .production import (
    RENDER_KEYS,
    all_inputs,
    asset_of,
    assets_dir,
    preview_inputs,
    saved_render,
)
from .prompt import PROMPT_VERSION
from .scene_images import scene_image_file
from .scenes import (
    EDITABLE,
    SceneError,
    delete,
    duplicate,
    edit,
    find,
    history_size,
    merge_script,
    regenerate,
    reorder,
    scenes_of,
    trimmed,
    undo,
    video_defaults,
    voice_request,
)
from .script import (
    MAX_SECONDS,
    SCENE_PAUSE,
    WPM,
    ScriptFailed,
    ScriptRequest,
    cache_key,
    check_edit,
    count_words,
    demo_script,
    generate_script,
    timing_notes,
    word_budget,
)
from .tts import TTSFailed, TTSUnavailable, build_providers
from .voice import VoiceRequest, scene_key, speak_text, speech_meta
from .worker import add_cost, remove_story_files, story_dir

logger = logging.getLogger(__name__)

DOCUMENT_VERSION = 1
FREE_SCRIPT = {
    "seconds": 0.0,
    "inputTokens": 0,
    "outputTokens": 0,
    "cacheReadTokens": 0,
    "costUsd": 0.0,
    "cached": False,
}
RATE_LIMIT = 6  # script generations (and voice requests) per creator per minute
PLAYBACK_SECONDS = 30 * 60


def request_of(document: dict) -> ScriptRequest:
    return ScriptRequest(**document["request"])


def script_digest(script: dict) -> str:
    """What the voice depends on: the spoken text of each scene, in order."""
    return cache.digest([s["narration"] for s in script["scenes"]])


def voice_view(document: dict) -> dict | None:
    voice = document.get("voice")
    if not voice:
        return None
    keys = ("provider", "voice", "speed", "durationSec", "tooLong", "scenes", "words")
    keys += ("timingSources", "characters", "costUsd", "cachedScenes", "loudness")
    return {
        **{key: voice[key] for key in keys},
        # The script changed after this voice was generated: it no longer matches.
        "stale": voice["scriptDigest"] != script_digest(document["script"]),
    }


def view(record: StoryRecord) -> dict:
    document = record.document
    request, script = request_of(document), document["script"]
    low, high = word_budget(request.seconds)
    voice = voice_view(document)
    warnings = timing_notes(script, request)
    if voice and voice["tooLong"] and not voice["stale"]:
        warnings.append(
            f"The voiceover runs {voice['durationSec']:.0f} seconds; Shorts must stay under "
            f"{MAX_SECONDS}. Shorten the script, then generate the voice again."
        )
    pending = document.get("voiceRequest") if record.status == "voicing" else None
    return {
        "id": record.id,
        "title": record.title,
        "status": record.status,
        "revision": record.revision,
        "createdAt": record.createdAt,
        "updatedAt": record.updatedAt,
        "genre": request.genre,
        "targetSeconds": request.seconds,
        "tone": request.tone,
        "topic": request.topic or None,
        "story": request.story or None,
        "script": script,
        "scriptSource": document["scriptSource"],
        "wordCount": sum(count_words(s["narration"]) for s in script["scenes"]),
        "wordBudget": [low, high],
        "warnings": warnings,
        "voice": voice,
        "voiceJob": {
            "request": (
                {key: pending[key] for key in ("provider", "voice", "speed")} if pending else None
            ),
            "progress": record.progress if pending else None,
            "error": document.get("voiceError") if record.status == "voice_failed" else None,
            "stalled": False,
        },
        "renderJob": {
            "request": render_settings(document) if record.status == "rendering" else None,
            # While AI pictures are drawn (0-0.9), then the encode; None for plain renders.
            "progress": record.progress if record.status == "rendering" else None,
            "error": document.get("renderError") if record.status == "render_failed" else None,
            "stalled": False,
        },
        "images": images_view(document.get("images")),
        "renderSettings": render_settings(document, saved=True),
        "lastRenderId": document.get("lastRenderId"),
        "usage": usage_view(document.get("usage") or {}),
    }


def images_view(images: dict | None) -> dict | None:
    """The AI pictures of the last render: engine, variant and each scene's prompt."""
    if not images:
        return None
    return {
        "provider": images["provider"],
        "variant": images["variant"],
        "scenes": [
            {"id": s["id"], "prompt": s["prompt"], "cached": s["cached"]} for s in images["scenes"]
        ],
    }


def usage_view(usage: dict) -> dict:
    """The last run of each step (time, tokens or characters, cost) and the story's total."""
    return {
        "script": usage.get("script"),
        "voice": usage.get("voice"),
        "render": usage.get("render"),
        "images": usage.get("images"),
        "totalCostUsd": round(usage.get("totalCostUsd", 0.0), 6),
    }


def render_settings(document: dict, saved=False) -> dict | None:
    """The pending render request, or (saved=True) the saved settings: the last
    render's or the editor's, or the genre defaults when neither exists."""
    if not saved:
        pending = document.get("renderRequest")
        return {key: pending[key] for key in RENDER_KEYS} if pending else None
    return saved_render(document)


def summary(record: StoryRecord) -> dict:
    document = record.document
    return {
        "id": record.id,
        "title": record.title,
        "status": record.status,
        "genre": document["request"]["genre"],
        "targetSeconds": document["request"]["seconds"],
        "estimatedSeconds": document["script"]["estimated_seconds"],
        "createdAt": record.createdAt,
        "updatedAt": record.updatedAt,
    }


class StoryService:
    def __init__(
        self, database, settings, clock, model_factory=None, providers=None, image_providers=None
    ):
        self.database, self.settings, self.clock = database, settings, clock
        self.model_factory = model_factory or self.claude
        self.providers = providers if providers is not None else build_providers(settings)
        self.image_providers = (
            image_providers if image_providers is not None else build_image_providers(settings)
        )

    def claude(self):
        return build_llm(
            self.settings,
            self.settings.story_model,
            self.settings.story_effort,
            self.settings.story_fallbacks,
            purpose="Story",
            max_tokens=8000,
        )

    def now(self) -> int:
        return int(self.clock() * 1000)

    def owned(self, db, user_id: str, story_id: str) -> StoryRecord:
        record = db.get(StoryRecord, story_id)
        if not record or record.userId != user_id:
            raise ApiError("NOT_FOUND", "Story not found.", 404)
        return record

    def write(
        self, request: ScriptRequest, extra=None, shorten: dict | None = None, user_id=None
    ) -> dict:
        """A script for `request`: from the cache, the demo writer, or the model.

        Model token usage is recorded for `user_id`, also when the script is rejected."""
        model = self.settings.story_model
        key = cache_key(request, model, self.settings.story_effort, extra)
        hit = cache.load(self.settings.media_dir, "scripts", key)
        if hit:
            logger.info("Story script cache hit (%s, %ss): free", request.genre, request.seconds)
            return {**hit, "usage": {**FREE_SCRIPT, "cached": True}}
        if model == "demo":
            script, usage = demo_script(request), dict(FREE_SCRIPT)
        else:
            llm = self.model_factory()
            started = time.monotonic()
            try:
                script, _notes = generate_script(llm, request, shorten)
            except LLMUnavailable as exc:
                raise ApiError("STORY_MODEL_UNAVAILABLE", str(exc), 503)
            except ScriptFailed as exc:
                logger.warning("Story script rejected twice: %s", exc)
                raise ApiError(
                    "SCRIPT_FAILED",
                    "The AI couldn't write a usable script. Try again or rephrase the topic.",
                    422,
                )
            finally:
                if user_id:
                    self.record_tokens(user_id, getattr(llm, "usage", None))
            used = getattr(llm, "usage", None)
            logger.info(
                "Story script written in %.1fs (%s, %ss); LLM %s",
                time.monotonic() - started,
                request.genre,
                request.seconds,
                used.summary() if used else "n/a",
            )
            usage = (
                {
                    "seconds": round(used.seconds, 3),
                    "inputTokens": used.input_tokens,
                    "outputTokens": used.output_tokens,
                    "cacheReadTokens": used.cache_read_tokens,
                    "costUsd": None if used.cost is None else round(used.cost, 6),
                    "cached": False,
                }
                if used
                else dict(FREE_SCRIPT)
            )
        result = {"script": script, "model": model, "prompt": PROMPT_VERSION}
        cache.save(self.settings.media_dir, "scripts", key, result)
        return {**result, "usage": usage}

    def limit(self, user_id: str):
        """Per-minute limit, then one monthly AI action, for a script request."""
        with self.database.transaction() as db:
            rate_limit(db, user_id, "story_script", self.now(), RATE_LIMIT)
            charge_action(db, self.settings, user_id, "story_script", self.now())

    def record_tokens(self, user_id: str, usage) -> None:
        try:
            with self.database.transaction() as db:
                record_tokens(db, user_id, "story_script", usage, self.now())
        except Exception:  # accounting never fails the request
            logger.exception("Could not record AI token usage for user %s", user_id)

    def genres(self) -> list[dict]:
        return [genre.public() for genre in GENRES.values()]

    def create(self, user_id: str, body: dict) -> dict:
        request = ScriptRequest(
            genre=body["genre"],
            seconds=body["targetSeconds"],
            topic=(body.get("topic") or "").strip(),
            story=(body.get("story") or "").strip(),
            tone=(body.get("tone") or "").strip(),
        )
        self.limit(user_id)
        written = self.write(request, user_id=user_id)
        now = self.now()
        document = {
            "version": DOCUMENT_VERSION,
            "request": {
                "genre": request.genre,
                "seconds": request.seconds,
                "topic": request.topic,
                "story": request.story,
                "tone": request.tone,
            },
            "script": written["script"],
            "scriptSource": "generated",
            "scriptModel": written["model"],
            "scriptPrompt": written["prompt"],
            "variant": 0,
            "usage": add_cost({}, "script", written["usage"]),
            # A new story starts with a voice, so it can be previewed and rendered at once.
            "defaults": {"voicePreset": self.default_voice_preset(), "stylePreset": None},
            # Filled by later steps: voice, scene timings, background, music, style.
            "voice": None,
            "timings": None,
            "background": None,
            "music": None,
            "style": None,
        }
        with self.database.transaction() as db:
            record = StoryRecord(
                id=oid("sty"),
                userId=user_id,
                title=written["script"]["title"],
                status="draft",
                revision=1,
                document=document,
                createdAt=now,
                updatedAt=now,
            )
            db.add(record)
            db.flush()
            return self.view(record)

    def list(self, user_id: str) -> list[dict]:
        with self.database.sessions() as db:
            records = db.scalars(
                select(StoryRecord)
                .where(StoryRecord.userId == user_id)
                .order_by(StoryRecord.createdAt.desc(), StoryRecord.id)
            )
            return [summary(record) for record in records]

    def get(self, user_id: str, story_id: str) -> dict:
        with self.database.sessions() as db:
            record = self.owned(db, user_id, story_id)
            result = self.view(record)
            if self.stalled(db, record):
                if record.status == "previewing":
                    result["previewStalled"] = True
                else:
                    key = "voiceJob" if record.status == "voicing" else "renderJob"
                    result[key]["stalled"] = True
            return result

    def stalled(self, db, record: StoryRecord) -> bool:
        """A queued voice/render job that no up-to-date worker is around to pick up."""
        from .worker import STALE_WORKER_SECONDS

        if record.status not in ("voicing", "rendering", "previewing") or record.leaseOwner:
            return False
        now = self.now()
        if now - record.updatedAt < 20_000:  # just queued: give the worker a moment
            return False
        recent = now - STALE_WORKER_SECONDS * 1000
        beating = db.scalar(
            select(WorkerHeartbeatRecord.owner)
            .where(WorkerHeartbeatRecord.seenAt >= recent)
            .limit(1)
        )
        # A worker busy with a long job (FLUX pictures, a transcription) cannot beat, but
        # holds a live lease on that job: it is alive and will get to this one next.
        busy = db.scalar(
            select(StoryRecord.id)
            .where(StoryRecord.leaseOwner.is_not(None), StoryRecord.leaseUntil >= now)
            .limit(1)
        ) or db.scalar(
            select(JobRecord.id)
            .where(JobRecord.leaseOwner.is_not(None), JobRecord.leaseUntil >= now)
            .limit(1)
        )
        return beating is None and busy is None

    def check_revision(self, record: StoryRecord, revision: int):
        if record.revision != revision:
            raise ApiError(
                "STALE_REVISION",
                "This story changed in another tab. Reload it to see the latest script.",
                409,
            )

    def check_idle(self, record: StoryRecord):
        if record.status in ("voicing", "rendering"):
            what = (
                "voice is being generated" if record.status == "voicing" else "Short is rendering"
            )
            raise ApiError("STORY_BUSY", f"The {what}. Wait for it to finish.", 409)

    def save_script(self, user_id, story_id, revision, script, source, extra=None) -> dict:
        with self.database.transaction() as db:
            record = self.owned(db, user_id, story_id)
            self.check_revision(record, revision)
            self.check_idle(record)
            script = merge_script(record.document, script)
            document = {**record.document, "script": script, "scriptSource": source}
            if extra:
                document.update(extra)
            record.update(
                document=document,
                title=script["title"],
                revision=record.revision + 1,
                updatedAt=self.now(),
            )
            db.flush()
            return self.view(record)

    def edit(self, user_id: str, story_id: str, revision: int, script: dict) -> dict:
        with self.database.sessions() as db:
            request = request_of(self.owned(db, user_id, story_id).document)
        try:
            checked, _warnings = check_edit(script, request)
        except InvalidOutput as exc:
            raise ApiError("INVALID_SCRIPT", str(exc), 422)
        return self.save_script(user_id, story_id, revision, checked, "edited")

    def regenerate(self, user_id: str, story_id: str, revision: int, shorten=False) -> dict:
        """A new script for the same request; `shorten` rewrites the current one shorter."""
        with self.database.sessions() as db:
            record = self.owned(db, user_id, story_id)
            self.check_revision(record, revision)
            self.check_idle(record)
            document = record.document
        request = request_of(document)
        self.limit(user_id)
        if shorten:
            current = document["script"]
            written = self.write(
                request, {"shorten": cache.digest(current)}, shorten=current, user_id=user_id
            )
            variant = document["variant"]
        else:
            variant = document["variant"] + 1
            written = self.write(request, {"variant": variant}, user_id=user_id)
        return self.save_script(
            user_id,
            story_id,
            revision,
            written["script"],
            "generated",
            {
                "variant": variant,
                "scriptModel": written["model"],
                "scriptPrompt": written["prompt"],
                "usage": add_cost(document.get("usage") or {}, "script", written["usage"]),
            },
        )

    def delete(self, user_id: str, story_id: str):
        with self.database.transaction() as db:
            record = self.owned(db, user_id, story_id)
            project = db.get(ProjectRecord, record.document.get("projectId") or "")
            if project and project.status != "deleted":
                # Removes its renders and cancels queued posts, like deleting a project.
                Store(db, self.settings, self.clock).delete(project)
            db.delete(record)
        remove_story_files(self.settings.media_dir, story_id)

    # ---------- render ----------

    def assets(self, user_id: str) -> dict:
        with self.database.sessions() as db:
            backgrounds = visuals.available(db, self.settings, user_id, self.image_providers)
        return {
            "backgrounds": backgrounds,
            "music": music.available(self.settings),
            "captionPresets": [
                {"id": preset.id, "label": preset.label} for preset in PRESETS.values()
            ],
        }

    def request_render(self, user_id: str, story_id: str, body: dict) -> dict:
        """Queue the final render; the processing worker picks it up (status "rendering")."""
        if body["captionPreset"] not in PRESETS:
            raise ApiError("INVALID_INPUT", "Choose one of the available caption styles.", 422)
        if body.get("music") and music.resolve(self.settings, body["music"]) is None:
            raise ApiError("MUSIC_UNAVAILABLE", "That music track is not available.", 409)
        self.limit(user_id)
        with self.database.transaction() as db:
            record = self.owned(db, user_id, story_id)
            self.check_revision(record, body["revision"])
            self.check_idle(record)
            self.check_voices(record.document, body.get("voiceStale", False))
            background = (
                body.get("background") or render_settings(record.document, True)["background"]
            )
            reference = self.check_background(db, user_id, background)
            record.document = {
                **record.document,
                "renderRequest": {
                    "id": oid("rrq"),
                    "voiceStale": bool(body.get("voiceStale")),
                    "background": reference,
                    "music": body.get("music") or None,
                    "captionPreset": body["captionPreset"],
                    "captions": body["captions"],
                    "titleCard": body["titleCard"],
                    "requestedAt": self.now(),
                },
                "renderError": None,
                # A new variant re-rolls every scene's seed: fresh pictures, same prompts.
                "imageVariant": record.document.get("imageVariant", 0)
                + bool(body.get("newImages")),
            }
            record.update(
                status="rendering",
                attempts=0,
                progress=None,
                leaseOwner=None,
                leaseUntil=None,
                revision=record.revision + 1,
                updatedAt=self.now(),
            )
            db.flush()
            return self.view(record)

    def renders(self, user_id: str, story_id: str) -> "list[dict]":
        """This story's renders, newest first, shaped like clip renders."""
        from ..routers.media import media_signature

        now = self.now()
        with self.database.sessions() as db:
            record = self.owned(db, user_id, story_id)
            project_id = record.document.get("projectId")
            rows = list(
                db.scalars(
                    select(RenderRecord)
                    .where(
                        RenderRecord.projectId == (project_id or ""),
                        RenderRecord.clipId == story_id,
                        RenderRecord.expiresAt > now,
                    )
                    .order_by(RenderRecord.createdAt.desc(), RenderRecord.id)
                )
            )
        expires = now // 1000 + PLAYBACK_SECONDS
        items = []
        for render in rows:
            signature = media_signature(render.id, expires, self.settings.media_signing_key)
            url = f"/v1/rendered/{render.id}?expires={expires}&signature={signature}"
            items.append(
                {
                    "id": render.id,
                    "projectId": render.projectId,
                    "clipId": render.clipId,
                    "filename": render.fileName,
                    "resolution": render.resolution,
                    "durationSec": render.durationSec,
                    "bytes": render.sizeBytes,
                    "createdAt": render.createdAt,
                    "expiresAt": render.expiresAt,
                    "url": url,
                    "downloadUrl": url + "&download=true",
                    "framing": render.framing or "crop",
                    "captions": render.captions is not None,
                    "captionPreset": (render.captions or {}).get("preset"),
                }
            )
        return items

    # ---------- voiceover ----------

    def voices(self) -> dict:
        default = self.settings.story_tts_provider
        return {
            "defaultProvider": default if default in self.providers else None,
            # The demo tone voice is for offline testing: shown only when it is the default.
            "providers": [
                provider.public()
                for name, provider in self.providers.items()
                if name != "demo" or default == "demo"
            ],
        }

    def request_voice(self, user_id: str, story_id: str, body: dict) -> dict:
        """Queue voice generation; the processing worker picks it up (status "voicing")."""
        provider = self.providers.get(body["provider"])
        if provider is None:
            raise ApiError("INVALID_INPUT", "Choose one of the available voice providers.", 422)
        reason = provider.unavailable_reason()
        if reason:
            raise ApiError("VOICE_UNAVAILABLE", reason, 409)
        if body["voice"] not in {voice.id for voice in provider.voices()}:
            raise ApiError("INVALID_INPUT", f"Choose one of the {provider.label} voices.", 422)
        low, high = provider.speed_range
        speed = provider.default_speed if body.get("speed") is None else body["speed"]
        if not low <= speed <= high:
            raise ApiError(
                "INVALID_INPUT",
                f"Choose a speed between {low:g}x and {high:g}x for this voice.",
                422,
            )
        self.limit(user_id)
        with self.database.transaction() as db:
            record = self.owned(db, user_id, story_id)
            self.check_revision(record, body["revision"])
            self.check_idle(record)
            record.document = {
                **record.document,
                "voiceRequest": {
                    "id": oid("vrq"),
                    "provider": provider.id,
                    "voice": body["voice"],
                    "speed": round(speed, 2),
                    "scriptDigest": script_digest(record.document["script"]),
                    "requestedAt": self.now(),
                },
                "voiceError": None,
            }
            record.update(
                status="voicing",
                attempts=0,
                progress=0.0,
                leaseOwner=None,
                leaseUntil=None,
                revision=record.revision + 1,
                updatedAt=self.now(),
            )
            db.flush()
            return self.view(record)

    def playback(self, user_id: str, story_id: str) -> dict:
        from ..routers.media import media_signature

        with self.database.sessions() as db:
            voice = self.owned(db, user_id, story_id).document.get("voice")
        if not voice:
            raise ApiError("NOT_FOUND", "This story has no voiceover yet.", 404)
        expires = int(self.clock()) + PLAYBACK_SECONDS
        signature = media_signature(f"story:{story_id}", expires, self.settings.media_signing_key)
        return {
            "url": f"/v1/story-audio/{story_id}?expires={expires}&signature={signature}",
            "expiresAt": expires * 1000,
        }

    def image_links(self, user_id: str, story_id: str) -> "list[dict]":
        """Signed thumbnail links for the last render's AI pictures."""
        from ..routers.media import media_signature

        with self.database.sessions() as db:
            images = self.owned(db, user_id, story_id).document.get("images")
        if not images:
            return []
        expires = int(self.clock()) + PLAYBACK_SECONDS
        links = []
        for scene in images["scenes"]:
            message = f"story-image:{story_id}:{scene['id']}"
            signature = media_signature(message, expires, self.settings.media_signing_key)
            url = (
                f"/v1/story-images/{story_id}/{scene['id']}?expires={expires}&signature={signature}"
            )
            links.append({"id": scene["id"], "url": url})
        return links

    def image_file(self, story_id: str, scene_id: int):
        """A scene's cached picture, for a request that already passed the signature."""
        with self.database.sessions() as db:
            record = db.get(StoryRecord, story_id)
            images = record.document.get("images") if record else None
        scene = next((s for s in (images or {}).get("scenes", []) if s["id"] == scene_id), None)
        path = scene_image_file(self.settings, scene["key"]) if scene else None
        if not path or not path.is_file():
            raise ApiError("NOT_FOUND", "Picture not found.", 404)
        return path

    def voice_file(self, story_id: str):
        """The current voiceover file, for a request that already passed the signature."""
        with self.database.sessions() as db:
            record = db.get(StoryRecord, story_id)
            voice = record.document.get("voice") if record else None
        path = story_dir(self.settings.media_dir, story_id) / voice["file"] if voice else None
        if not path or not path.is_file():
            raise ApiError("NOT_FOUND", "Voiceover not found.", 404)
        return path

    # ---------- scene editor ----------

    def view(self, record: StoryRecord) -> dict:
        """The story plus what the scene editor shows: per-scene voice, trim words,
        thumbnails, previews and undo, and the total length."""
        result = view(record)
        document = record.document
        tasks = document.get("tasks") or []
        errors = document.get("taskErrors") or {}
        queued = {str(t.get("sceneId")) if t["kind"] == "scene" else "all" for t in tasks}
        info, total = [], 0.0
        for scene in scenes_of(document):
            entry = self.scene_info(record.id, document, scene, queued, errors)
            info.append(entry)
            if scene["enabled"]:
                total += (entry["spokenSeconds"] or entry["estimatedSeconds"]) + SCENE_PAUSE
        result["script"] = {**document["script"], "scenes": scenes_of(document)}
        result["defaults"] = video_defaults(document)
        result["scenes"] = info
        result["totalSeconds"] = round(total + OUTRO if info else 0.0, 1)
        result["previewStalled"] = False
        all_preview = document.get("allPreview") or {}
        ready = all_preview.get("inputs") == all_inputs(document) and self.cache_file(
            "preview", all_preview.get("file")
        )
        result["preview"] = {
            "state": "queued" if "all" in queued else "ready" if ready else "none",
            "url": self.signed(record.id, "preview", all_preview["file"]) if ready else None,
            "error": errors.get("all"),
        }
        result["tasks"] = len(tasks)
        return result

    def voice_state(self, document: dict, scene: dict):
        """("ready" | "stale" | "missing" | "none", cached speech timing or None)."""
        request = voice_request(document, scene)
        provider = self.providers.get(request.provider) if request else None
        if not provider:
            return "none", None
        meta = speech_meta(provider, request, scene["narration"], self.settings, scene["take"])
        if meta:
            return "ready", meta
        voiced = str(scene["id"]) in (document.get("sceneVoices") or {}) or bool(
            document.get("voice")
        )
        return ("stale" if voiced else "missing"), None

    def scene_info(self, story_id, document, scene, queued, errors) -> dict:
        state, meta = self.voice_state(document, scene)
        words = count_words(scene["narration"])
        entry = {
            "id": scene["id"],
            "words": words,
            "estimatedSeconds": round(words * 60 / WPM, 1),
            "voice": state,
            "speechSeconds": None,
            "spokenSeconds": None,
            "wordTimes": [],
            "trimError": None,
            "voicePreset": scene["voicePreset"] or video_defaults(document)["voicePreset"],
            "stylePreset": scene["stylePreset"] or video_defaults(document)["stylePreset"],
            "thumbnailUrl": self.thumbnail(story_id, document, scene),
            "image": None,
            "preview": None,
            "error": errors.get(str(scene["id"])),
            "undo": history_size(document, scene["id"]),
        }
        if scene["image"]:
            asset = asset_of(document, scene["image"]["assetId"])
            entry["image"] = asset and public_asset(asset)
        if meta:
            entry["speechSeconds"] = meta["duration"]
            try:
                kept, cut_start, cut_end = trimmed(
                    meta["words"], meta["duration"], scene["trimStart"], scene["trimEnd"]
                )
                entry["spokenSeconds"] = round(cut_end - cut_start, 2)
                kept_starts = {round(w["start"] + cut_start, 3) for w in kept}
            except SceneError as exc:
                entry["trimError"] = str(exc)
                kept_starts = set()
            entry["wordTimes"] = [
                {
                    "text": w["text"],
                    "start": w["start"],
                    "end": w["end"],
                    "kept": round(w["start"], 3) in kept_starts,
                }
                for w in meta["words"]
            ]
        stored = (document.get("scenePreviews") or {}).get(str(scene["id"])) or {}
        current = stored.get("inputs") == preview_inputs(document, scene)
        ready = current and self.cache_file("preview", stored.get("file"))
        entry["preview"] = {
            "state": (
                "queued"
                if str(scene["id"]) in queued
                else "ready"
                if ready
                else "stale"
                if stored
                else "none"
            ),
            "url": self.signed(story_id, "preview", stored["file"]) if ready else None,
        }
        return entry

    def thumbnail(self, story_id, document, scene) -> str | None:
        if scene["image"]:
            asset = asset_of(document, scene["image"]["assetId"])
            return self.signed(story_id, "asset", asset["file"]) if asset else None
        digest = (document.get("scenePictures") or {}).get(str(scene["id"]))
        if not digest:
            last = next(
                (
                    s
                    for s in (document.get("images") or {}).get("scenes", [])
                    if s["id"] == scene["id"]
                ),
                None,
            )
            digest = last and last["key"]
        if digest and self.cache_file("image", digest):
            return self.signed(story_id, "image", digest)
        return None

    def cache_file(self, kind: str, name: str | None) -> Path | None:
        if not name or not NAME.match(name):
            return None
        folder, _mime = FILE_KINDS[kind]
        suffix = {"image": ".png", "preview": ".mp4", "sample": ".wav"}[kind]
        path = cache.cache_root(self.settings.media_dir) / folder / f"{name}{suffix}"
        return path if path.is_file() else None

    def signed(self, story_id: str, kind: str, name: str) -> str:
        from ..routers.media import media_signature

        # Links change only every half hour, so a polled view doesn't reload media.
        expires = (int(self.clock()) // 1800 + 2) * 1800
        message = f"story-file:{story_id}:{kind}:{name}"
        signature = media_signature(message, expires, self.settings.media_signing_key)
        return f"/v1/story-files/{story_id}/{kind}/{name}?expires={expires}&signature={signature}"

    def signed_file(self, story_id: str, kind: str, name: str) -> tuple[Path, str]:
        """The file behind a link that already passed its signature check."""
        if kind not in FILE_KINDS or not NAME.match(name):
            raise ApiError("NOT_FOUND", "File not found.", 404)
        if kind == "asset":
            path = assets_dir(self.settings.media_dir, story_id) / name
            path = path if path.is_file() else None
        else:
            path = self.cache_file(kind, name)
        if not path:
            raise ApiError("NOT_FOUND", "File not found.", 404)
        return path, FILE_KINDS[kind][1]

    def presets(self) -> dict:
        default = self.settings.story_tts_provider
        voices = []
        for preset in voice_presets().values():
            if preset.provider == "demo" and default != "demo":
                continue  # offline test tones only where they are the default
            provider = self.providers.get(preset.provider)
            reason = None
            if provider is None:
                reason = "This voice engine is not set up on this server."
            else:
                reason = provider.unavailable_reason()
                if not reason and preset.voice not in {v.id for v in provider.voices()}:
                    reason = "This voice is not in the engine's voice list."
            voices.append(
                {
                    "id": preset.id,
                    "label": preset.label,
                    "description": preset.description,
                    "provider": preset.provider,
                    "available": reason is None,
                    "reason": reason,
                }
            )
        styles = [
            {
                "id": p.id,
                "label": p.label,
                "description": p.description,
                "captionPreset": p.caption_preset,
                "motion": p.motion,
            }
            for p in style_presets().values()
        ]
        return {"voices": voices, "styles": styles}

    def default_voice_preset(self) -> str | None:
        """The first usable preset of the configured voice engine (STORY_TTS_PROVIDER)."""
        usable = [v for v in self.presets()["voices"] if v["available"]]
        preferred = [v for v in usable if v["provider"] == self.settings.story_tts_provider]
        return (preferred or usable or [{"id": None}])[0]["id"]

    def check_voices(self, document: dict, may_speak: bool):
        """Before rendering: every scene needs a voice, current unless it may be spoken."""
        states = [self.voice_state(document, s)[0] for s in scenes_of(document) if s["enabled"]]
        if "none" in states:
            raise ApiError("VOICE_REQUIRED", "Choose a voice for the video first.", 409)
        if may_speak:
            return
        if not document.get("voice") and not document.get("sceneVoices"):
            raise ApiError("VOICE_REQUIRED", "Generate the voice before rendering.", 409)
        if any(state != "ready" for state in states):
            raise ApiError(
                "VOICE_STALE",
                "Some scenes changed since their voice was made. Generate it again.",
                409,
            )

    def check_background(self, db, user_id: str, background: dict) -> dict:
        offered = {
            (item["kind"], item["id"])
            for item in visuals.available(db, self.settings, user_id, self.image_providers)
        }
        ref_id = background.get("id") or background.get("name") or background.get("projectId")
        if (background.get("kind"), ref_id) not in offered:
            raise ApiError(
                "BACKGROUND_UNAVAILABLE", "Choose one of the available backgrounds.", 409
            )
        return visuals.reference({"kind": background["kind"], "id": ref_id})

    def change(self, user_id, story_id, revision, apply) -> dict:
        """One editor change: `apply(db, record) -> document`, saved as a new revision."""
        with self.database.transaction() as db:
            record = self.owned(db, user_id, story_id)
            self.check_revision(record, revision)
            self.check_idle(record)
            try:
                document = apply(db, record)
            except SceneError as exc:
                status = 404 if exc.code == "NOT_FOUND" else 422
                raise ApiError(exc.code, str(exc), status) from exc
            record.update(
                document={**document, "scriptSource": "edited"},
                title=document["script"]["title"],
                revision=record.revision + 1,
                updatedAt=self.now(),
            )
            db.flush()
            return self.view(record)

    def update_settings(self, user_id: str, story_id: str, body: dict) -> dict:
        """Title, hook, the video's default voice and style, and render settings."""

        def apply(db, record):
            document = dict(record.document)
            script = dict(document["script"])
            for field in ("title", "hook"):
                if body.get(field) is not None:
                    value = " ".join(body[field].split())
                    if not value:
                        raise SceneError("INVALID_INPUT", f"The {field} can't be empty.")
                    script[field] = value
            document["script"] = script
            defaults = video_defaults(document)
            if "voicePreset" in body:
                if body["voicePreset"] is not None and body["voicePreset"] not in voice_presets():
                    raise SceneError("INVALID_INPUT", "Choose one of the voice presets.")
                defaults["voicePreset"] = body["voicePreset"]
            if "stylePreset" in body:
                if body["stylePreset"] is not None and body["stylePreset"] not in style_presets():
                    raise SceneError("INVALID_INPUT", "Choose one of the visual styles.")
                defaults["stylePreset"] = body["stylePreset"]
            document["defaults"] = defaults
            saved = saved_render(document)
            style = {key: saved[key] for key in ("captionPreset", "captions", "titleCard")}
            if body.get("captionPreset") is not None:
                if body["captionPreset"] not in PRESETS:
                    raise SceneError("INVALID_INPUT", "Choose one of the caption styles.")
                style["captionPreset"] = body["captionPreset"]
            for field in ("captions", "titleCard"):
                if body.get(field) is not None:
                    style[field] = body[field]
            document["style"] = style
            if body.get("background") is not None:
                try:
                    document["background"] = self.check_background(
                        db, record.userId, body["background"]
                    )
                except ApiError as exc:
                    raise SceneError(exc.code, exc.message) from exc
            if "music" in body:
                if body["music"] and music.resolve(self.settings, body["music"]) is None:
                    raise SceneError("MUSIC_UNAVAILABLE", "That music track is not available.")
                document["music"] = {"name": body["music"]} if body["music"] else None
            return document

        return self.change(user_id, story_id, body["revision"], apply)

    def edit_scene(self, user_id: str, story_id: str, scene_id: int, body: dict) -> dict:
        changes = {k: v for k, v in body.items() if k in EDITABLE}

        def apply(db, record):
            document = record.document
            image = changes.get("image")
            if image and str(image.get("assetId", "")).startswith("ai:"):
                document, asset_id = self.adopt_picture(record.id, document, image["assetId"][3:])
                changes["image"] = {"assetId": asset_id}
            document, _changed = edit(document, scene_id, changes)
            return document

        return self.change(user_id, story_id, body["revision"], apply)

    def duplicate_scene(self, user_id, story_id, scene_id, revision) -> dict:
        return self.change(
            user_id, story_id, revision, lambda db, r: duplicate(r.document, scene_id)[0]
        )

    def delete_scene(self, user_id, story_id, scene_id, revision) -> dict:
        return self.change(user_id, story_id, revision, lambda db, r: delete(r.document, scene_id))

    def reorder_scenes(self, user_id, story_id, revision, order) -> dict:
        return self.change(user_id, story_id, revision, lambda db, r: reorder(r.document, order))

    def undo_scene(self, user_id, story_id, scene_id, revision) -> dict:
        return self.change(user_id, story_id, revision, lambda db, r: undo(r.document, scene_id))

    def regenerate_scene(self, user_id, story_id, scene_id, revision) -> dict:
        """A new take of one scene (voice and AI picture), queued for a preview."""
        with self.database.transaction() as db:
            rate_limit(db, user_id, "story_preview", self.now(), PREVIEW_LIMIT)

        def apply(db, record):
            # Charged in the edit's transaction: a rejected edit (stale revision) is free.
            charge_action(db, self.settings, user_id, "story_preview", self.now())
            document = regenerate(record.document, scene_id)
            return queue_task(record, document, {"kind": "scene", "sceneId": scene_id})

        return self.change(user_id, story_id, revision, apply)

    def preview(self, user_id: str, story_id: str, scene_id: int | None = None) -> dict:
        """Queue a quick preview of one scene, or of the whole video."""
        with self.database.transaction() as db:
            rate_limit(db, user_id, "story_preview", self.now(), PREVIEW_LIMIT)
            record = self.owned(db, user_id, story_id)
            charge_action(db, self.settings, user_id, "story_preview", self.now())
            if scene_id is not None:
                try:
                    find(record.document, scene_id)
                except SceneError as exc:
                    raise ApiError(exc.code, str(exc), 404) from exc
            task = (
                {"kind": "scene", "sceneId": scene_id} if scene_id is not None else {"kind": "all"}
            )
            record.document = queue_task(record, record.document, task)
            record.updatedAt = self.now()
            db.flush()
            return self.view(record)

    def voice_sample(self, user_id: str, story_id: str, body: dict) -> dict:
        """Speak one sentence with a voice preset now; returns a playback link."""
        preset = voice_presets().get(body["preset"])
        if preset is None:
            raise ApiError("INVALID_INPUT", "Choose one of the voice presets.", 422)
        provider = self.providers.get(preset.provider)
        reason = provider.unavailable_reason() if provider else "This voice engine is not set up."
        if reason:
            raise ApiError("VOICE_UNAVAILABLE", reason, 409)
        with self.database.transaction() as db:
            rate_limit(db, user_id, "story_sample", self.now(), SAMPLE_LIMIT)
            record = self.owned(db, user_id, story_id)
            text = SAMPLE_TEXT
            if body.get("sceneId") is not None:
                try:
                    _index, scene = find(record.document, body["sceneId"])
                except SceneError as exc:
                    raise ApiError(exc.code, str(exc), 404) from exc
                text = first_sentence(scene["narration"]) or SAMPLE_TEXT
        request = VoiceRequest(preset.provider, preset.voice, preset.speed)
        try:
            _pcm, meta, cached = speak_text(
                provider,
                request,
                text,
                {},
                self.settings,
                ffmpeg_path(self.settings.ffmpeg_binary),
                None,
            )
        except TTSUnavailable as exc:
            raise ApiError("VOICE_UNAVAILABLE", str(exc), 503) from exc
        except (TTSFailed, AudioFailed) as exc:
            raise ApiError("VOICE_FAILED", str(exc), 502) from exc
        if not cached and provider.cost_per_character:
            cost = round(meta["characters"] * provider.cost_per_character, 6)
            with self.database.transaction() as db:
                record = self.owned(db, user_id, story_id)
                usage = add_cost(record.document.get("usage") or {}, "sample", {"costUsd": cost})
                record.document = {**record.document, "usage": usage}
        name = cache.digest(scene_key(provider, request, text))
        url = self.signed(story_id, "sample", name)
        return {"url": url, "expiresAt": int(url.split("expires=")[1].split("&")[0]) * 1000}

    # ---------- image library ----------

    def library(self, user_id: str, story_id: str) -> "list[dict]":
        """This story's images: uploads and adopted AI pictures, plus AI pictures drawn
        for its scenes that can be picked for another scene."""
        with self.database.sessions() as db:
            document = self.owned(db, user_id, story_id).document
        items = [
            {**public_asset(a), "url": self.signed(story_id, "asset", a["file"])}
            for a in document.get("assets") or []
        ]
        adopted = {a.get("pictureKey") for a in document.get("assets") or []}
        digests = list((document.get("scenePictures") or {}).values())
        digests += [s["key"] for s in (document.get("images") or {}).get("scenes", [])]
        for digest in dict.fromkeys(digests):
            if digest in adopted or not self.cache_file("image", digest):
                continue
            items.append(
                {
                    "id": f"ai:{digest}",
                    "source": "ai",
                    "name": "AI picture",
                    "licence": "ai-generated",
                    "credit": "",
                    "sourceUrl": None,
                    "width": None,
                    "height": None,
                    "addedAt": None,
                    "url": self.signed(story_id, "image", digest),
                }
            )
        return items

    def adopt_picture(self, story_id: str, document: dict, digest: str):
        """Copy an AI picture drawn for this story into its library: (document, id)."""
        existing = next(
            (a for a in document.get("assets") or [] if a.get("pictureKey") == digest), None
        )
        if existing:
            return document, existing["id"]
        drawn = set((document.get("scenePictures") or {}).values()) | {
            s["key"] for s in (document.get("images") or {}).get("scenes", [])
        }
        source = self.cache_file("image", digest) if digest in drawn else None
        if not source:
            raise SceneError("INVALID_INPUT", "That picture is no longer available.")
        data = source.read_bytes()
        background = saved_render(document)["background"]
        provider = self.image_providers.get(background.get("id")) if background else None
        asset = self.store_asset(
            story_id,
            data,
            {
                "source": "ai",
                "name": "AI picture",
                "licence": "ai-generated",
                "credit": f"Generated with {provider.label if provider else 'an image model'}",
                "sourceUrl": None,
                "pictureKey": digest,
                "model": provider.model if provider else None,
            },
        )
        return {**document, "assets": [*(document.get("assets") or []), asset]}, asset["id"]

    def store_asset(self, story_id: str, png: bytes, details: dict) -> dict:
        folder = assets_dir(self.settings.media_dir, story_id)
        folder.mkdir(parents=True, exist_ok=True)
        asset_id = oid("img")
        name = f"{asset_id}.png"
        (folder / name).write_bytes(png)
        width, height = png_size(png)
        return {
            "id": asset_id,
            "file": name,
            "sha256": hashlib.sha256(png).hexdigest(),
            "width": width,
            "height": height,
            "bytes": len(png),
            "addedAt": self.now(),
            **details,
        }

    def add_image(self, user_id: str, story_id: str, data: bytes, mime: str, details: dict) -> dict:
        """Add an uploaded image to the story's library with its source and licence."""
        if mime not in IMAGE_TYPES:
            raise ApiError("UNSUPPORTED_MEDIA", "Upload a PNG, JPEG or WebP image.", 415)
        if not details.get("rightsConfirmed"):
            raise ApiError(
                "RIGHTS_REQUIRED",
                "Confirm that you own this image or have a licence to use it.",
                422,
            )
        licence = details.get("licence")
        if licence not in LICENCES:
            raise ApiError("INVALID_INPUT", "Choose the image's licence.", 422)
        credit = " ".join((details.get("credit") or "").split())[:300]
        if licence in ("licensed", "cc-by") and not credit:
            raise ApiError(
                "INVALID_INPUT", "Say who to credit or which licence covers this image.", 422
            )
        source_url = (details.get("sourceUrl") or "").strip()[:500] or None
        if source_url and not source_url.startswith(("https://", "http://")):
            raise ApiError("INVALID_INPUT", "The source must be a web address.", 422)
        with self.database.sessions() as db:
            document = self.owned(db, user_id, story_id).document
            if len(document.get("assets") or []) >= MAX_ASSETS:
                raise ApiError(
                    "LIMIT_REACHED", f"A story's library holds at most {MAX_ASSETS} images.", 409
                )
        png = normalize_image(ffmpeg_path(self.settings.ffmpeg_binary), data)
        asset = self.store_asset(
            story_id,
            png,
            {
                "source": "upload",
                "name": (details.get("filename") or "image")[:120],
                "licence": licence,
                "credit": credit,
                "sourceUrl": source_url,
                "addedBy": user_id,
            },
        )
        with self.database.transaction() as db:
            record = self.owned(db, user_id, story_id)
            record.document = {
                **record.document,
                "assets": [*(record.document.get("assets") or []), asset],
            }
            record.updatedAt = self.now()
        logger.info(
            "Story %s: image %s added (%s, %s)", story_id, asset["id"], licence, asset["bytes"]
        )
        return {**public_asset(asset), "url": self.signed(story_id, "asset", asset["file"])}


# ---------- editor helpers ----------

NAME = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
# Files the editor shows: uploaded images, AI pictures, previews and voice samples.
FILE_KINDS = {
    "asset": ("", "image/png"),
    "image": ("images", "image/png"),
    "preview": ("previews", "video/mp4"),
    "sample": ("tts", "audio/wav"),
}
PREVIEW_LIMIT = 30  # previews and regenerations per creator per minute
SAMPLE_LIMIT = 10
SAMPLE_TEXT = "Here is how this voice will sound in your story."
IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp"}
MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_ASSETS = 60
LICENCES = {"own", "licensed", "cc0", "cc-by"}


def public_asset(asset: dict) -> dict:
    return {
        key: asset.get(key)
        for key in (
            "id",
            "source",
            "name",
            "licence",
            "credit",
            "sourceUrl",
            "width",
            "height",
            "addedAt",
        )
    }


def first_sentence(text: str) -> str:
    match = re.match(r"(.+?[.!?])(\s|$)", text.strip())
    return (match.group(1) if match else text.strip())[:160]


def png_size(png: bytes) -> tuple[int, int]:
    if png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR":
        raise ApiError("UNSUPPORTED_MEDIA", "That image could not be read.", 415)
    return int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")


def normalize_image(ffmpeg: str, data: bytes) -> bytes:
    """Decode an upload and re-encode it as a PNG of at most 2160 px on its long side.
    Re-encoding proves the file is a real image and drops its metadata (EXIF, GPS)."""
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory() as work:
        source, output = Path(work) / "upload", Path(work) / "image.png"
        source.write_bytes(data)
        scale = "scale='if(gt(iw,ih),min(2160,iw),-2)':'if(gt(iw,ih),-2,min(2160,ih))'"
        command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source)]
        command += ["-frames:v", "1", "-vf", scale, "-map_metadata", "-1", str(output)]
        try:
            result = subprocess.run(command, capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ApiError("UNSUPPORTED_MEDIA", "That image could not be read.", 415) from exc
        if result.returncode or not output.is_file():
            raise ApiError("UNSUPPORTED_MEDIA", "That image could not be read.", 415)
        png = output.read_bytes()
    width, height = png_size(png)
    if min(width, height) < 320:
        raise ApiError("IMAGE_TOO_SMALL", "Use an image at least 320 pixels on each side.", 422)
    return png


def queue_task(record: StoryRecord, document: dict, task: dict) -> dict:
    """Queue a preview (replacing a queued one for the same target); a story not busy
    with a voice or render job starts "previewing", which doesn't block edits."""
    from .worker import JOBS

    same = lambda t: t["kind"] == task["kind"] and t.get("sceneId") == task.get("sceneId")
    tasks = [t for t in document.get("tasks") or [] if not same(t)]
    document = {**document, "tasks": [*tasks, {**task, "id": oid("tsk")}]}
    if record.status not in JOBS:
        document["restStatus"] = record.status
        record.status = "previewing"
        record.leaseOwner = record.leaseUntil = None
        record.attempts = 0
        record.progress = None
    return document
