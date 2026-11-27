"""The scene list of a story, as the light editor sees it.

A story's script already holds its scenes (`narration`, `visual_description`,
`mood`). The editor adds, per scene:

  enabled      False leaves the scene out of previews and renders
  trimStart    seconds into the scene's spoken audio where it starts (0)
  trimEnd      seconds into it where it ends (None: the end); both snap to words
  image        None (the story background or an AI picture) or {"assetId": ...}
  voicePreset  None (the video default) or a voice preset id
  stylePreset  None (the video default) or a style preset id
  take         bumped by Regenerate: a new AI picture seed and a fresh voice take

Scene ids are stable: reordering moves scenes, never renumbers them, so nothing
keyed by a scene (cache entries, undo history) changes when the order does.

Every edit keeps the scene's previous version in document["sceneHistory"], so Undo
puts back the text, picture and settings together, and the outputs cached for that
version are reused as they are.
"""

import copy

from . import cache
from .presets import StylePreset, VoicePreset, legacy_style, style_presets, voice_presets
from .script import LIMITS, MAX_SCENES, MIN_SCENES, WPM, count_words
from .voice import VoiceRequest

HISTORY_LIMIT = 20
EDITABLE = (
    "narration",
    "visual_description",
    "mood",
    "enabled",
    "trimStart",
    "trimEnd",
    "image",
    "voicePreset",
    "stylePreset",
)
# Changing one of these needs the scene to be spoken again.
VOICE_FIELDS = ("narration", "voicePreset")
LEAD = 0.05  # seconds kept before the first word of a trimmed scene
TAIL = 0.08  # and after its last word


class SceneError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def defaults(scene: dict) -> dict:
    """A scene with every editor field present (older stories have only the script)."""
    return {
        "enabled": True,
        "trimStart": 0.0,
        "trimEnd": None,
        "image": None,
        "voicePreset": None,
        "stylePreset": None,
        "take": 0,
        **scene,
    }


def scenes_of(document: dict) -> list[dict]:
    return [defaults(scene) for scene in document["script"]["scenes"]]


def find(document: dict, scene_id: int) -> tuple[int, dict]:
    for index, scene in enumerate(scenes_of(document)):
        if scene["id"] == scene_id:
            return index, scene
    raise SceneError("NOT_FOUND", "That scene no longer exists. Reload the story.")


def video_defaults(document: dict) -> dict:
    return {"voicePreset": None, "stylePreset": None, **(document.get("defaults") or {})}


def with_scenes(document: dict, scenes: list[dict]) -> dict:
    script = {**document["script"], "scenes": scenes}
    script["estimated_seconds"] = round(estimate(scenes))
    return {**document, "script": script}


def remember(document: dict, scene: dict) -> dict:
    """Keep `scene` (its version before an edit) for Undo."""
    history = dict(document.get("sceneHistory") or {})
    versions = [*history.get(str(scene["id"]), []), copy.deepcopy(scene)][-HISTORY_LIMIT:]
    history[str(scene["id"])] = versions
    return {**document, "sceneHistory": history}


def check_value(field: str, value, scene: dict):
    if field in ("narration", "visual_description", "mood"):
        if not isinstance(value, str):
            raise SceneError("INVALID_INPUT", f"{field} must be text.")
        value = " ".join(value.split())
        if len(value) > LIMITS[field]:
            raise SceneError(
                "INVALID_INPUT", f"Keep {field.replace('_', ' ')} under {LIMITS[field]} characters."
            )
        if field != "mood" and not value:
            what = "narration" if field == "narration" else "picture description"
            raise SceneError("INVALID_INPUT", f"A scene needs a {what}.")
        return value
    if field == "enabled":
        return bool(value)
    if field in ("trimStart", "trimEnd"):
        if value is None:
            return 0.0 if field == "trimStart" else None
        if not isinstance(value, int | float) or value < 0 or value > 600:
            raise SceneError("INVALID_INPUT", "Trim points are seconds from 0 to 600.")
        return round(float(value), 3)
    if field == "image":
        if value is None:
            return None
        if not isinstance(value, dict) or not isinstance(value.get("assetId"), str):
            raise SceneError("INVALID_INPUT", "Pick an image from the library.")
        return {"assetId": value["assetId"]}
    if field == "voicePreset":
        if value is not None and value not in voice_presets():
            raise SceneError("INVALID_INPUT", "Choose one of the voice presets.")
        return value
    if field == "stylePreset":
        if value is not None and value not in style_presets():
            raise SceneError("INVALID_INPUT", "Choose one of the visual styles.")
        return value
    raise SceneError("INVALID_INPUT", f"{field} can't be edited.")


def edit(document: dict, scene_id: int, changes: dict) -> tuple[dict, bool]:
    """Apply `changes` to one scene. Returns (document, changed)."""
    index, scene = find(document, scene_id)
    updated = dict(scene)
    for field, value in changes.items():
        updated[field] = check_value(field, value, scene)
    if updated["narration"] != scene["narration"]:
        # The old trim points refer to words that may be gone: start untrimmed.
        updated["trimStart"], updated["trimEnd"] = 0.0, None
    if updated["trimEnd"] is not None and updated["trimEnd"] <= updated["trimStart"]:
        raise SceneError("INVALID_INPUT", "The trim end must come after its start.")
    if updated["image"] and updated["image"]["assetId"] not in {
        asset["id"] for asset in document.get("assets") or []
    }:
        raise SceneError("INVALID_INPUT", "That image is not in this story's library.")
    if updated == scene:
        return document, False
    scenes = scenes_of(document)
    scenes[index] = updated
    if not any(s["enabled"] for s in scenes):
        raise SceneError("INVALID_INPUT", "Keep at least one scene switched on.")
    return with_scenes(remember(document, scene), scenes), True


def regenerate(document: dict, scene_id: int) -> dict:
    """A new take of one scene: fresh AI picture seed and voice, everything else equal."""
    index, scene = find(document, scene_id)
    scenes = scenes_of(document)
    scenes[index] = {**scene, "take": scene["take"] + 1}
    return with_scenes(remember(document, scene), scenes)


def undo(document: dict, scene_id: int) -> dict:
    index, _scene = find(document, scene_id)
    history = dict(document.get("sceneHistory") or {})
    versions = list(history.get(str(scene_id), []))
    if not versions:
        raise SceneError("NOTHING_TO_UNDO", "This scene has no earlier version.")
    previous = versions.pop()
    history[str(scene_id)] = versions
    scenes = scenes_of(document)
    scenes[index] = defaults(previous)
    return {**with_scenes(document, scenes), "sceneHistory": history}


def reorder(document: dict, order: list[int]) -> dict:
    scenes = {scene["id"]: scene for scene in scenes_of(document)}
    if sorted(order) != sorted(scenes) or len(set(order)) != len(order):
        raise SceneError("INVALID_INPUT", "List every scene exactly once.")
    return with_scenes(document, [scenes[scene_id] for scene_id in order])


def duplicate(document: dict, scene_id: int) -> tuple[dict, int]:
    index, scene = find(document, scene_id)
    scenes = scenes_of(document)
    if len(scenes) >= MAX_SCENES:
        raise SceneError("INVALID_INPUT", f"A story can have at most {MAX_SCENES} scenes.")
    new_id = max(s["id"] for s in scenes) + 1
    scenes.insert(index + 1, {**copy.deepcopy(scene), "id": new_id})
    return with_scenes(document, scenes), new_id


def delete(document: dict, scene_id: int) -> dict:
    _index, _scene = find(document, scene_id)
    scenes = [s for s in scenes_of(document) if s["id"] != scene_id]
    if len(scenes) < MIN_SCENES or not any(s["enabled"] for s in scenes):
        raise SceneError("INVALID_INPUT", "Keep at least one scene switched on.")
    history = {k: v for k, v in (document.get("sceneHistory") or {}).items() if k != str(scene_id)}
    return {**with_scenes(document, scenes), "sceneHistory": history}


def merge_script(document: dict, script: dict) -> dict:
    """A whole edited script (the older Script editor): keep each surviving scene's
    editor fields, matched by id."""
    current = {scene["id"]: scene for scene in scenes_of(document)}
    scenes = []
    for scene in script["scenes"]:
        before = current.get(scene["id"])
        merged = {**before, **scene} if before else defaults(scene)
        if before and merged["narration"] != before["narration"]:
            merged["trimStart"], merged["trimEnd"] = 0.0, None
        scenes.append(merged)
    return {**script, "scenes": scenes}


# ---------- what a scene sounds and looks like ----------


def estimate(scenes: list[dict]) -> float:
    """Spoken length of the enabled scenes at 140 words per minute, with pauses."""
    from .script import SCENE_PAUSE

    on = [s for s in scenes if s.get("enabled", True)]
    return sum(count_words(s["narration"]) * 60 / WPM for s in on) + SCENE_PAUSE * len(on)


def voice_preset_for(document: dict, scene: dict) -> VoicePreset | None:
    preset_id = scene["voicePreset"] or video_defaults(document)["voicePreset"]
    return voice_presets().get(preset_id) if preset_id else None


def voice_request(document: dict, scene: dict) -> VoiceRequest | None:
    """The voice for a scene: its preset, the video's default preset, or (stories voiced
    before presets) the voice the whole story was generated with."""
    preset = voice_preset_for(document, scene)
    if preset:
        return VoiceRequest(preset.provider, preset.voice, preset.speed)
    legacy = document.get("voice") or document.get("voiceRequest")
    if legacy:
        return VoiceRequest(legacy["provider"], legacy["voice"], legacy["speed"])
    return None


def style_for(document: dict, scene: dict, caption_preset: str) -> StylePreset:
    preset_id = scene["stylePreset"] or video_defaults(document)["stylePreset"]
    return style_presets().get(preset_id) or legacy_style(caption_preset)


def trimmed(words: list[dict], duration: float, start: float, end: float | None):
    """Snap a scene's trim to whole words: (kept words re-timed from 0, cut start,
    cut end). Words partly outside [start, end] are dropped."""
    end = duration if end is None else min(end, duration)
    if start <= 0 and end >= duration:
        return words, 0.0, duration
    kept = [i for i, w in enumerate(words) if w["start"] >= start - 1e-6 and w["end"] <= end + 1e-6]
    if not kept:
        raise SceneError("TRIM_EMPTY", "That trim leaves no words. Widen it.")
    first, last = kept[0], kept[-1]
    before = words[first - 1]["end"] if first else 0.0
    after = words[last + 1]["start"] if last + 1 < len(words) else duration
    cut_start = max(before, words[first]["start"] - LEAD, 0.0)
    cut_end = min(after, words[last]["end"] + TAIL, duration)
    kept_words = [
        {
            **words[i],
            "start": round(words[i]["start"] - cut_start, 3),
            "end": round(words[i]["end"] - cut_start, 3),
        }
        for i in kept
    ]
    return kept_words, round(cut_start, 3), round(cut_end, 3)


def history_size(document: dict, scene_id: int) -> int:
    return len((document.get("sceneHistory") or {}).get(str(scene_id), []))


def digest(value) -> str:
    return cache.digest(value)
