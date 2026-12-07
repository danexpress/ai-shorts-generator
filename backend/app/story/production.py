"""Turn a story's scenes into render plans: speech, picture and style for each scene.

Shared by scene previews, "Preview all" and the final render (app/story/worker.py),
so a preview shows exactly what the final Short will contain.
"""

from dataclasses import dataclass, field
from pathlib import Path

from ..captions.presets import DEFAULT_PRESET
from ..errors import ApiError
from . import cache
from .genres import GENRES
from .images import ImageProvider
from .pipeline import Picture, ScenePlan, plan_scene
from .scene_images import scene_picture, scene_prompt, scene_seed
from .scenes import SceneError, scenes_of, style_for, voice_request
from .tts import TTSFailed
from .visuals import LoopBackground
from .voice import cached_speech, scene_key, speak_text

RENDER_KEYS = ("background", "music", "captionPreset", "captions", "titleCard")


def saved_render(document: dict) -> dict:
    """The video's saved background, music and caption settings (the last render's, or
    the genre defaults when it was never rendered)."""
    style = document.get("style") or {}
    genre = GENRES.get(document["request"]["genre"])
    return {
        "background": document.get("background")
        or {"kind": "bundled", "id": genre.default_background if genre else "midnight"},
        "music": (document.get("music") or {}).get("name"),
        "captionPreset": style.get("captionPreset") or DEFAULT_PRESET,
        "captions": style.get("captions", True),
        "titleCard": style.get("titleCard", "title"),
    }


def preview_inputs(document: dict, scene: dict) -> str:
    """A hash of everything a scene's preview depends on, taken from the document
    alone: a preview whose hash still matches is up to date."""
    saved = saved_render(document)
    asset = asset_of(document, scene["image"]["assetId"]) if scene["image"] else None
    request = voice_request(document, scene)
    return cache.digest(
        {
            "scene": {
                key: scene[key]
                for key in ("narration", "visual_description", "mood", "trimStart", "trimEnd")
            },
            "take": scene["take"],
            "image": asset["sha256"] if asset else None,
            "voice": [request.provider, request.voice, request.speed] if request else None,
            "style": style_for(document, scene, saved["captionPreset"]).key(),
            "background": saved["background"],
            "captions": saved["captions"],
            "variant": document.get("imageVariant", 0),
            "genre": document["request"]["genre"],
        }
    )


def all_inputs(document: dict) -> str:
    return cache.digest([preview_inputs(document, s) for s in scenes_of(document) if s["enabled"]])


class NeedsVoice(Exception):
    """A scene's voice is missing or out of date and this job may not speak it."""


def assets_dir(media_dir: Path, story_id: str) -> Path:
    return (Path(media_dir) / "stories" / story_id / "assets").resolve()


def asset_of(document: dict, asset_id: str) -> dict | None:
    return next((a for a in document.get("assets") or [] if a["id"] == asset_id), None)


def loop_picture(source: LoopBackground) -> Picture:
    stat = source.path.stat()
    key = {
        "loop": source.path.name,
        "bytes": stat.st_size,
        "mtime": int(stat.st_mtime),
        "start": source.start,
    }
    return Picture("loop", source.path, key, darken=source.darken, start=source.start)


@dataclass
class Production:
    settings: object
    ffmpeg: str
    story_id: str
    document: dict
    providers: dict
    caption_preset: str
    captions: bool
    image_provider: ImageProvider | None = None  # AI pictures for scenes without an image
    loop: Picture | None = None  # otherwise the story's looping background
    transcriber_factory: object = None
    images: list[dict] = field(default_factory=list)  # AI pictures used, for the document
    spoken: dict = field(default_factory=dict)  # scene id -> speech digest
    characters: int = 0  # newly billed TTS characters
    cost: float = 0.0

    def enabled(self) -> list[dict]:
        return [s for s in scenes_of(self.document) if s["enabled"]]

    def speech(self, scene: dict, scenes: list[dict], may_speak: bool):
        """(pcm, meta, speech digest) for a scene, speaking it if allowed."""
        request = voice_request(self.document, scene)
        if request is None:
            raise ApiError("VOICE_REQUIRED", "Choose a voice for the video first.", 409)
        provider = self.providers.get(request.provider)
        if provider is None:
            raise ApiError("VOICE_UNAVAILABLE", "That voice is not set up on this server.", 409)
        take = scene["take"]
        digest = cache.digest(scene_key(provider, request, scene["narration"], take))
        hit = cached_speech(provider, request, scene["narration"], self.settings, take)
        if hit:
            self.spoken[scene["id"]] = digest
            return hit[0], hit[1], digest
        if not may_speak:
            raise NeedsVoice(scene["id"])
        reason = provider.unavailable_reason()
        if reason:
            raise ApiError("VOICE_UNAVAILABLE", reason, 409)
        index = next(i for i, s in enumerate(scenes) if s["id"] == scene["id"])
        context = {
            "previous": scenes[index - 1]["narration"] if index else "",
            "next": scenes[index + 1]["narration"] if index + 1 < len(scenes) else "",
        }
        pcm, meta, cached = speak_text(
            provider,
            request,
            scene["narration"],
            context,
            self.settings,
            self.ffmpeg,
            self.transcriber_factory,
            take,
        )
        if not cached:
            self.characters += meta["characters"]
            self.cost += meta["characters"] * provider.cost_per_character
        self.spoken[scene["id"]] = digest
        return pcm, meta, digest

    def picture(self, scene: dict) -> Picture:
        if scene["image"]:
            asset = asset_of(self.document, scene["image"]["assetId"])
            path = assets_dir(self.settings.media_dir, self.story_id) / (asset or {}).get(
                "file", ""
            )
            if not asset or not path.is_file():
                raise ApiError(
                    "IMAGE_UNAVAILABLE",
                    f"Scene {scene['id']}'s image is missing. Pick another.",
                    409,
                )
            return Picture("image", path, {"asset": asset["sha256"]})
        if self.image_provider:
            path, entry = scene_picture(
                self.image_provider,
                self.settings,
                self.story_id,
                self.document.get("imageVariant", 0),
                scene,
                self.document["request"]["genre"],
            )
            self.images.append(entry)
            return Picture("image", path, {"ai": entry["key"]})
        if self.loop:
            return self.loop
        raise ApiError("BACKGROUND_UNAVAILABLE", "Choose a background first.", 409)

    def plan(self, scene: dict, scenes: list[dict], may_speak: bool) -> ScenePlan:
        pcm, meta, digest = self.speech(scene, scenes, may_speak)
        style = style_for(self.document, scene, self.caption_preset)
        try:
            return plan_scene(scene, pcm, meta, digest, self.picture(scene), style, self.captions)
        except SceneError as exc:
            raise ApiError(exc.code, f"Scene {scene['id']}: {exc}", 409) from exc

    def ai_entry(self, scene: dict) -> dict:
        """The prompt and seed an AI picture for `scene` would use (without drawing it)."""
        return {
            "prompt": scene_prompt(scene, self.document["request"]["genre"]),
            "seed": scene_seed(self.story_id, self.document.get("imageVariant", 0), scene),
        }


__all__ = [
    "NeedsVoice",
    "Production",
    "TTSFailed",
    "all_inputs",
    "asset_of",
    "assets_dir",
    "loop_picture",
    "preview_inputs",
    "saved_render",
]
