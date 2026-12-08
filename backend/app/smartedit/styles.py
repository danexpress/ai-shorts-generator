"""Smart Edit subtitle styles, stored as JSON so new ones need no code.

Built-in styles live in app/smartedit/subtitle_presets/*.json; more can be added in
SUBTITLE_PRESETS_DIR (same format, one style per file; a file there with the id of a
built-in one replaces it). Each file is checked against `SubtitleStyle` when loaded: a
file that doesn't parse, or names a font that isn't bundled, is skipped with a log line.

Coordinates and sizes are on the 1080x1920 canvas (libass scales them for previews).
The three original caption presets exist here too, with the same ids and look, so
edits saved with them keep working. The normal editor's captions are unchanged.
"""

import json
import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ..captions.presets import FONTS_DIR

logger = logging.getLogger(__name__)
BUILT_IN = Path(__file__).resolve().parent / "subtitle_presets"
DEFAULT_STYLE = "clean-bold"
EMOJI_FONT = "Noto Emoji"  # NotoEmoji-Bold.ttf in the caption fonts (OFL)
HEX = r"^#[0-9A-Fa-f]{6}$"


class SubtitleBox(BaseModel):
    model_config = ConfigDict(extra="forbid")
    color: str = Field(pattern=HEX)
    opacity: float = Field(ge=0, le=1)
    padding: float = Field(ge=0, le=60)


class SubtitleStyle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z0-9-]{2,40}$")
    label: str = Field(max_length=60)
    description: str = Field(max_length=300)
    font_file: str
    font_name: str
    font_size: int = Field(ge=40, le=220)
    text_color: str = Field(pattern=HEX)
    active_color: str = Field(pattern=HEX)
    outline_color: str = Field(pattern=HEX)
    outline: float = Field(default=0, ge=0, le=20)
    shadow: float = Field(default=0, ge=0, le=20)
    shadow_color: str = Field(default="#000000", pattern=HEX)
    shadow_opacity: float = Field(default=0, ge=0, le=1)
    inactive_opacity: float = Field(default=1.0, ge=0.2, le=1)
    uppercase: bool = False
    letter_spacing: float = Field(default=0, ge=-5, le=20)
    line_height: float = Field(default=1.1, ge=0.8, le=2)
    position: float = Field(default=0.67, ge=0.1, le=0.9)  # default vertical centre
    # word: the spoken word changes colour; fill: everything said so far does;
    # none: no highlight (lines just appear).
    highlight: Literal["word", "fill", "none"] = "word"
    active_scale: int = Field(default=100, ge=100, le=150)  # % size of the spoken word
    pop_ms: int = Field(default=0, ge=0, le=400)  # the spoken word grows in over this long
    scale_in_ms: int = Field(default=0, ge=0, le=400)  # each line scales in
    fade_in_ms: int = Field(default=0, ge=0, le=400)  # each line fades in
    max_words: int = Field(default=3, ge=1, le=3)  # words per line at most
    emphasis_color: str | None = Field(default=None, pattern=HEX)
    emphasis_scale: int = Field(default=110, ge=100, le=150)
    box: SubtitleBox | None = None  # an opaque box behind each line

    @field_validator("font_file")
    @classmethod
    def bundled(cls, value):
        if "/" in value or not (FONTS_DIR / value).is_file():
            raise ValueError(f"font {value!r} isn't in the bundled caption fonts")
        return value

    def public(self) -> dict:
        return self.model_dump()


def load_folder(folder: Path) -> dict[str, SubtitleStyle]:
    styles = {}
    for path in sorted(folder.glob("*.json")):
        try:
            style = SubtitleStyle.model_validate(json.loads(path.read_text("utf-8")))
        except (OSError, ValueError, ValidationError) as exc:
            logger.warning("Skipped subtitle style %s: %s", path.name, exc)
            continue
        styles[style.id] = style
    return styles


@lru_cache(maxsize=4)
def load(extra_dir: str = "") -> dict[str, SubtitleStyle]:
    styles = load_folder(BUILT_IN)
    if extra_dir:
        folder = Path(extra_dir).expanduser()
        if folder.is_dir():
            styles.update(load_folder(folder))
        else:
            logger.warning("SUBTITLE_PRESETS_DIR %s doesn't exist", folder)
    return styles


def styles() -> dict[str, SubtitleStyle]:
    return load(os.environ.get("SUBTITLE_PRESETS_DIR", "").strip())


def get_style(style_id: str | None) -> SubtitleStyle:
    available = styles()
    return available.get(style_id or DEFAULT_STYLE) or available[DEFAULT_STYLE]
