"""Voice and visual style presets for the scene editor, defined as data.

The bundled presets are `voices.json` and `styles.json` next to this file. Set
STORY_PRESETS_DIR to a folder holding your own `voices.json` and/or `styles.json`
to replace them (a file missing there falls back to the bundled one). Files are
read and validated once, when the server or worker starts.

A voice preset names a TTS provider, one of its voices and a speed. A style preset
picks a caption preset, optional font and colour overrides, and the pan/zoom motion
of the scene picture.
"""

import json
import os
import re
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path

from ...captions.presets import FONTS_DIR, PRESETS, CaptionPreset

BUNDLED_DIR = Path(__file__).resolve().parent
MOTIONS = ("varied", "push-in", "pull-out", "drift-right", "drift-up", "none")
COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")
ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


class PresetError(ValueError):
    """A preset file is missing, malformed or refers to something that doesn't exist."""


@dataclass(frozen=True)
class VoicePreset:
    id: str
    label: str
    description: str
    provider: str
    voice: str
    speed: float


@dataclass(frozen=True)
class StylePreset:
    id: str
    label: str
    description: str
    caption_preset: str
    motion: str
    font: str | None = None
    text_color: str | None = None
    active_color: str | None = None

    def captions(self) -> CaptionPreset:
        """The caption preset with this style's font and colour overrides applied."""
        base = PRESETS[self.caption_preset]
        changes = {}
        if self.font:
            changes.update(font_file=self.font, font_name=font_name(self.font))
        if self.text_color:
            changes["text_color"] = self.text_color.upper()
        if self.active_color:
            changes["active_color"] = self.active_color.upper()
        return replace(base, **changes) if changes else base

    def key(self) -> dict:
        """Everything about this style that changes a rendered scene."""
        return {
            "captionPreset": self.caption_preset,
            "motion": self.motion,
            "font": self.font,
            "textColor": self.text_color,
            "activeColor": self.active_color,
        }


def font_name(font_file: str) -> str:
    """The libass font name of a bundled font, as the caption presets spell it."""
    for preset in PRESETS.values():
        if preset.font_file == font_file:
            return preset.font_name
    return Path(font_file).stem.replace("-", " ")


def _text(item: dict, field: str, where: str, limit: int = 120) -> str:
    value = item.get(field)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise PresetError(f'{where}: "{field}" must be text of 1-{limit} characters.')
    return value.strip()


def _items(name: str, key: str) -> list[dict]:
    custom = os.environ.get("STORY_PRESETS_DIR", "").strip()
    path = Path(custom).expanduser() / name if custom else None
    if not path or not path.is_file():
        path = BUNDLED_DIR / name
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise PresetError(f"{path}: {exc}") from exc
    items = data.get(key) if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        raise PresetError(f'{path}: expected {{"{key}": [ ... ]}} with at least one preset.')
    ids = [item.get("id") if isinstance(item, dict) else None for item in items]
    for index, item_id in enumerate(ids, 1):
        if not isinstance(item_id, str) or not ID.match(item_id):
            raise PresetError(
                f"{path}: preset {index} needs an id of lowercase letters, digits, -."
            )
    if len(set(ids)) != len(ids):
        raise PresetError(f"{path}: preset ids must be unique.")
    return items


def parse_voices(items: list[dict]) -> dict[str, VoicePreset]:
    presets = {}
    for item in items:
        where = f"Voice preset {item['id']}"
        speed = item.get("speed", 1.0)
        if not isinstance(speed, int | float) or not 0.5 <= speed <= 2.0:
            raise PresetError(f'{where}: "speed" must be a number from 0.5 to 2.0.')
        presets[item["id"]] = VoicePreset(
            id=item["id"],
            label=_text(item, "label", where),
            description=item.get("description", "") or "",
            provider=_text(item, "provider", where, 40),
            voice=_text(item, "voice", where, 100),
            speed=round(float(speed), 2),
        )
    return presets


def parse_styles(items: list[dict]) -> dict[str, StylePreset]:
    presets = {}
    for item in items:
        where = f"Style preset {item['id']}"
        caption = item.get("captionPreset")
        if caption not in PRESETS:
            raise PresetError(f'{where}: "captionPreset" must be one of {", ".join(PRESETS)}.')
        motion = item.get("motion", "varied")
        if motion not in MOTIONS:
            raise PresetError(f'{where}: "motion" must be one of {", ".join(MOTIONS)}.')
        font = item.get("font")
        if font is not None and (
            not isinstance(font, str) or "/" in font or not (FONTS_DIR / font).is_file()
        ):
            raise PresetError(f'{where}: "font" must be a font file in {FONTS_DIR}.')
        colors = {}
        for field in ("textColor", "activeColor"):
            value = item.get(field)
            if value is not None and (not isinstance(value, str) or not COLOR.match(value)):
                raise PresetError(f'{where}: "{field}" must look like #RRGGBB.')
            colors[field] = value
        presets[item["id"]] = StylePreset(
            id=item["id"],
            label=_text(item, "label", where),
            description=item.get("description", "") or "",
            caption_preset=caption,
            motion=motion,
            font=font,
            text_color=colors["textColor"],
            active_color=colors["activeColor"],
        )
    return presets


@cache
def voice_presets() -> dict[str, VoicePreset]:
    return parse_voices(_items("voices.json", "voices"))


@cache
def style_presets() -> dict[str, StylePreset]:
    return parse_styles(_items("styles.json", "styles"))


def legacy_style(caption_preset: str) -> StylePreset:
    """The style of a story rendered before style presets: its caption preset, and the
    motions cycling scene by scene."""
    return StylePreset("legacy", "Legacy", "", caption_preset, "varied")
