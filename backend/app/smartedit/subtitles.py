"""Animated subtitles (ASS) for a Smart Edit, synced to each word.

- Words come from the cut map (output time), so subtitles stay right after any re-cut.
- 1-3 words per line (the EDL's `words_per_line`, capped by the style's `max_words`).
- Word-by-word highlight: one dialogue event per word, starting exactly at the word's
  aligned start (ASS times are in centiseconds), so the highlight moves on time.
- The spoken word can pop (grow in over `pop_ms`), lines can scale or fade in.
- Emphasis words (chosen by the AI draft or the creator) get the style's emphasis colour
  and size; an optional emoji (off by default) follows a key word, in Noto Emoji.
- Each line is placed by `layout.place`: inside the platform's safe zone and, with
  placement "auto", clear of faces and inset overlays.
"""

from ..captions.chunking import ChunkOptions, apply_min_duration, chunk_words
from ..captions.formats import ass_alpha, ass_color, ass_time, chunk_lines, escape_ass
from ..captions.measure import text_width
from . import layout
from .edl import EDL, CutMap
from .styles import EMOJI_FONT, SubtitleStyle, get_style

LINE_CHARS = 16


def chunks_for(edl: EDL, words: list[dict], style: SubtitleStyle) -> list[dict]:
    """Caption lines in output time; each word keeps its id (for emphasis and emoji)."""
    cut_map = CutMap(edl.segments)
    heard = [
        {"id": w["id"], "text": w["text"], "start": w["start"], "end": w["end"]}
        for w in cut_map.words(words)
    ]
    per_line = min(edl.subtitles.words_per_line, style.max_words)
    options = ChunkOptions(max_words=per_line, max_line_chars=LINE_CHARS, max_lines=2)
    chunks = chunk_words(heard, options)
    return apply_min_duration(chunks, options.min_duration, 0.0, cut_map.duration)


def shown(text: str, style: SubtitleStyle) -> str:
    return escape_ass(text.upper() if style.uppercase else text)


def block_size(texts: list[str], style: SubtitleStyle, platform: str) -> tuple[int, float, float]:
    """(scale %, width px, height px) of a caption block that fits the safe zone."""
    lines = chunk_lines(texts, LINE_CHARS, 2)
    widths = [
        text_width(
            " ".join(texts[i] for i in line), style.font_file, style.font_size, style.letter_spacing
        )
        for line in lines
    ]
    grow = max(style.active_scale, style.emphasis_scale if style.emphasis_color else 100) / 100
    pad = 2 * ((style.box.padding if style.box else 0) + style.outline)
    widest = max(widths) * grow + pad if widths else 0
    room = layout.max_width(platform)
    scale = min(100, int(room / widest * 100)) if widest else 100
    height = len(lines) * style.font_size * style.line_height * scale / 100 + pad
    return scale, min(widest * scale / 100, room), height


def style_line(style: SubtitleStyle) -> str:
    boxed = style.box is not None
    values = [
        "Sub",
        style.font_name,
        style.font_size,
        ass_color(style.text_color, style.inactive_opacity),
        ass_color(style.active_color),
        ass_color(style.box.color, style.box.opacity) if boxed else ass_color(style.outline_color),
        ass_color(style.shadow_color, style.shadow_opacity),
        0, 0, 0, 0, 100, 100, style.letter_spacing, 0,
        3 if boxed else 1,  # 3: opaque box behind the text
        style.box.padding if boxed else style.outline,
        style.shadow,
        5, 0, 0, 0, 1,
    ]  # fmt: skip
    return "Style: " + ",".join(str(v) for v in values)


def word_text(index, active, words, texts, style, scale, emphasis, emoji) -> str:
    """One word's text with its override tags while word `active` is being spoken."""
    word = words[index]
    emphasised = word.get("id") in emphasis and style.emphasis_color
    spoken = active is not None and (
        index == active or (style.highlight == "fill" and index < active)
    )
    color = style.text_color
    if emphasised:
        color = style.emphasis_color
    if spoken and style.highlight != "none":
        color = style.active_color if not emphasised or index != active else style.emphasis_color
    size = scale * (style.emphasis_scale if emphasised else 100) / 100
    tags = f"\\1c&H{ass_color(color)[4:]}&\\fscx{size:.0f}\\fscy{size:.0f}"
    if style.inactive_opacity < 1:
        visible = active is not None and index <= active
        tags += f"\\1a{ass_alpha(1.0 if visible else style.inactive_opacity)}"
    if index == active and style.highlight != "none" and style.active_scale > 100:
        target = size * style.active_scale / 100
        if style.pop_ms:
            tags += f"\\fscx{size:.0f}\\fscy{size:.0f}\\t(0,{style.pop_ms},\\fscx{target:.0f}\\fscy{target:.0f})"
        else:
            tags += f"\\fscx{target:.0f}\\fscy{target:.0f}"
    text = "{" + tags + "}" + texts[index]
    if emoji.get(word.get("id")):
        text += (
            " {\\fn"
            + EMOJI_FONT
            + "\\1c&HFFFFFF&}"
            + escape_ass(emoji[word["id"]])
            + "{\\fn"
            + style.font_name
            + "}"
        )
    return text


def build(
    edl: EDL,
    words: list[dict],
    faces: dict | None = None,
    sizes: dict[str, tuple[int, int]] | None = None,
    disclosure: dict | None = None,
    hook: dict | None = None,
) -> tuple[str | None, dict | None, list[str]]:
    """(ASS document or None, caption snapshot, layout notes) for this edit. `hook` is an
    on-screen hook line {text, end} (the Clip Factory's per-variant hook)."""
    style = get_style(edl.subtitles.preset)
    platform = edl.meta.platform
    events, notes, placed = [], [], []
    chunks = chunks_for(edl, words, style) if edl.subtitles.enabled else []
    emphasis = set(edl.subtitles.emphasis)
    emoji = edl.subtitles.emoji if edl.subtitles.emoji_enabled else {}
    preferred = layout.CANVAS[1] * style.position
    for chunk in chunks:
        texts = [shown(w["text"], style) for w in chunk["words"]]
        scale, block_w, block_h = block_size(texts, style, platform)
        blockers = layout.face_rects(
            edl, faces, chunk["start"], chunk["end"]
        ) + layout.overlay_rects(edl, sizes or {}, chunk["start"], chunk["end"])
        y, clear = layout.place(
            preferred, edl.subtitles.placement, block_w, block_h, platform, blockers
        )
        if not clear:
            notes.append(
                f"Subtitles at {chunk['start']:.1f} s overlap a face or overlay wherever they go."
            )
        placed.append({"start": chunk["start"], "end": chunk["end"], "y": round(y)})
        lines = chunk_lines(texts, LINE_CHARS, 2)
        base = f"\\an5\\pos({layout.CANVAS[0] // 2},{round(y)})"
        steps = len(chunk["words"]) if style.highlight != "none" else 1
        for active in range(steps):
            begin = chunk["start"] if active == 0 else chunk["words"][active]["start"]
            finish = chunk["words"][active + 1]["start"] if active + 1 < steps else chunk["end"]
            entrance = ""
            if active == 0 and style.fade_in_ms:
                entrance += f"\\fad({style.fade_in_ms},0)"
            if active == 0 and style.scale_in_ms:
                entrance += f"\\fscx70\\fscy70\\t(0,{style.scale_in_ms},\\fscx100\\fscy100)"
            current = active if style.highlight != "none" else None
            rendered = "\\N".join(
                " ".join(
                    word_text(i, current, chunk["words"], texts, style, scale, emphasis, emoji)
                    for i in line
                )
                for line in lines
            )
            events.append(
                f"Dialogue: 0,{ass_time(begin)},{ass_time(finish)},Sub,,0,0,0,,{{{base}{entrance}}}{rendered}"
            )
    if not events and not disclosure and not hook:
        return None, None, notes
    document = "\n".join(
        [
            "[Script Info]",
            "ScriptType: v4.00+",
            f"PlayResX: {layout.CANVAS[0]}",
            f"PlayResY: {layout.CANVAS[1]}",
            "WrapStyle: 2",
            "ScaledBorderAndShadow: yes",
            "",
            "[V4+ Styles]",
            (
                "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
                "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
                "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"
            ),
            style_line(style),
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
            *events,
            "",
        ]
    )
    if disclosure:
        from ..captions.formats import with_disclosure

        document = with_disclosure(document, disclosure["text"], disclosure["end"])
    if hook and hook.get("text"):
        from ..captions.formats import with_hook

        document = with_hook(document, hook["text"], hook["end"])
    snapshot = (
        {"preset": style.id, "clipStart": 0.0, "chunks": chunks, "placement": placed}
        if chunks
        else None
    )
    return document, snapshot, notes
