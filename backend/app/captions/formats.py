"""ASS (karaoke, burned in) and SRT (plain) writers for caption chunks.

Chunk times are absolute source seconds; output times are relative to the clip
start because renders begin at the clip start.
"""

from .chunking import DEFAULT_OPTIONS, ChunkOptions, layout
from .measure import text_width
from .presets import CANVAS, CaptionPreset, max_text_width


def ass_color(hex_color: str, opacity: float = 1.0) -> str:
    value = hex_color.lstrip("#")
    red, green, blue = value[0:2], value[2:4], value[4:6]
    alpha = round((1 - opacity) * 255)
    return f"&H{alpha:02X}{blue}{green}{red}".upper()


def ass_alpha(opacity: float) -> str:
    return f"&H{round((1 - opacity) * 255):02X}&"


def ass_time(seconds: float) -> str:
    centis = max(0, round(seconds * 100))
    hours, rest = divmod(centis, 360_000)
    minutes, rest = divmod(rest, 6000)
    secs, centis = divmod(rest, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"


def srt_time(seconds: float) -> str:
    millis = max(0, round(seconds * 1000))
    hours, rest = divmod(millis, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def escape_ass(text: str) -> str:
    # Braces start override blocks and backslashes start tags; neither may leak in.
    return text.replace("\\", "⧵").replace("{", "(").replace("}", ")")


def chunk_lines(texts: list[str], max_chars: int, max_lines: int) -> list[list[int]]:
    """Word indexes per line. Edited chunks that no longer fit wrap greedily."""
    lines = layout(texts, max_chars, max_lines)
    if lines is None:
        lines, current = [], []
        for text in texts:
            if current and len(" ".join(current + [text])) > max_chars:
                lines.append(current)
                current = []
            current.append(text)
        lines.append(current)
    indexes, cursor = [], 0
    for line in lines:
        indexes.append(list(range(cursor, cursor + len(line))))
        cursor += len(line)
    return indexes


def display(text: str, preset: CaptionPreset) -> str:
    return text.upper() if preset.uppercase else text


def fit_scale(lines: list[str], preset: CaptionPreset) -> int:
    """Percent scale that keeps the widest line (incl. active-word pop) in the safe zone."""
    widest = max(
        text_width(line, preset.font_file, preset.font_size, preset.letter_spacing)
        for line in lines
    )
    widest = widest * max(100, preset.active_scale) / 100 + 2 * preset.outline
    return min(100, int(max_text_width() / widest * 100)) if widest else 100


def build_ass(
    chunks: list[dict],
    preset: CaptionPreset,
    clip_start: float,
    options: ChunkOptions = DEFAULT_OPTIONS,
) -> str:
    width, height = CANVAS
    style = ",".join(
        str(v)
        for v in [
            "Caption",
            preset.font_name,
            preset.font_size,
            ass_color(preset.text_color, preset.inactive_opacity),
            ass_color(preset.active_color),
            ass_color(preset.outline_color),
            ass_color(preset.shadow_color, preset.shadow_opacity),
            0,  # bold: the font file already has the intended weight
            0,
            0,
            0,
            100,
            100,
            preset.letter_spacing,
            0,
            1,  # outline + drop shadow
            preset.outline,
            preset.shadow,
            5,  # centred on \pos
            0,
            0,
            0,
            1,
        ]
    )
    events = []
    x, y = width // 2, round(height * preset.position)
    inactive, active = ass_alpha(preset.inactive_opacity), ass_alpha(1.0)
    text_c, active_c = ass_color(preset.text_color)[4:], ass_color(preset.active_color)[4:]
    for chunk in chunks:
        words = [escape_ass(display(w["text"], preset)) for w in chunk["words"]]
        lines = chunk_lines(words, options.max_line_chars, options.max_lines)
        scale = fit_scale([" ".join(words[i] for i in line) for line in lines], preset)
        pop = round(scale * preset.active_scale / 100)
        base = f"{{\\an5\\pos({x},{y})\\fscx{scale}\\fscy{scale}}}"
        for index, word in enumerate(chunk["words"]):
            start = chunk["start"] if index == 0 else word["start"]
            end = (
                chunk["words"][index + 1]["start"]
                if index + 1 < len(chunk["words"])
                else chunk["end"]
            )
            rendered = []
            for line in lines:
                parts = []
                for i in line:
                    if i == index:
                        parts.append(
                            f"{{\\1c&H{active_c}&\\1a{active}\\fscx{pop}\\fscy{pop}}}{words[i]}"
                            f"{{\\1c&H{text_c}&\\1a{inactive}\\fscx{scale}\\fscy{scale}}}"
                        )
                    elif i < index and preset.inactive_opacity < 1:
                        # Only upcoming words are dimmed; spoken ones stay at full opacity.
                        parts.append(f"{{\\1a{active}}}{words[i]}{{\\1a{inactive}}}")
                    else:
                        parts.append(words[i])
                rendered.append(" ".join(parts))
            text = "\\N".join(rendered)  # ASS hard line break
            events.append(
                f"Dialogue: 0,{ass_time(start - clip_start)},{ass_time(end - clip_start)},"
                f"Caption,,0,0,0,,{base}{text}"
            )
    return "\n".join(
        [
            "[Script Info]",
            "ScriptType: v4.00+",
            f"PlayResX: {width}",
            f"PlayResY: {height}",
            "WrapStyle: 2",
            "ScaledBorderAndShadow: yes",
            "",
            "[V4+ Styles]",
            (
                "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
                "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
                "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"
            ),
            f"Style: {style}",
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
            *events,
            "",
        ]
    )


def build_srt(chunks: list[dict], clip_start: float, options: ChunkOptions = DEFAULT_OPTIONS):
    cues = []
    for number, chunk in enumerate(chunks, 1):
        words = [w["text"] for w in chunk["words"]]
        lines = chunk_lines(words, options.max_line_chars, options.max_lines)
        text = "\n".join(" ".join(words[i] for i in line) for line in lines)
        cues.append(
            f"{number}\n{srt_time(chunk['start'] - clip_start)} --> "
            f"{srt_time(chunk['end'] - clip_start)}\n{text}\n"
        )
    return "\n".join(cues)


# Overlay layout on the 1080x1920 canvas, kept inside presets.SAFE_ZONE (below the
# platforms' top bar): the disclosure band first, then the hook line, then captions.
DISCLOSURE_TOP, DISCLOSURE_SIZE, DISCLOSURE_BOX = 250, 52, 14
HOOK_TOP, HOOK_SIZE, HOOK_OUTLINE, HOOK_LINES = 400, 76, 7, 2


def with_disclosure(ass: str | None, text: str, end: float, preset_id: str | None = None) -> str:
    """Add an on-screen disclosure (e.g. "#ad", "Paid partnership") from 0 s to `end`.

    It sits at the top of the frame in a boxed style so it can't be mistaken for, or hidden
    by, the karaoke captions. Without captions, a caption-free ASS document is created.
    """
    from .presets import get_preset

    preset = get_preset(preset_id)
    if ass is None:
        ass = build_ass([], preset, 0)
    style = (
        f"Style: Disclosure,{preset.font_name},{DISCLOSURE_SIZE},&H00FFFFFF,&H00FFFFFF,"
        f"&H00000000,&H66000000,0,0,0,0,100,100,0,0,3,{DISCLOSURE_BOX},0,8,80,80,"
        f"{DISCLOSURE_TOP},1"
    )
    lines = ass.split("\n")
    index = next(i for i, line in enumerate(lines) if line.startswith("Style: "))
    lines.insert(index + 1, style)
    event = f"Dialogue: 1,{ass_time(0)},{ass_time(end)},Disclosure,,0,0,0,,{escape_ass(text)}"
    while lines and lines[-1] == "":
        lines.pop()
    lines += [event, ""]
    return "\n".join(lines)


HOOK_SECONDS = 4.0  # on-screen hook text shows over the opening of the clip


def with_hook(ass: str | None, text: str, end: float, preset_id: str | None = None) -> str:
    """Add a bold on-screen hook line in the upper third from 0 s to `end`.

    It sits below the disclosure band (if any) and above the karaoke captions, wrapping
    within the safe margins of the platforms' UI.
    """
    from .presets import get_preset

    preset = get_preset(preset_id)
    if ass is None:
        ass = build_ass([], preset, 0)
    style = (
        f"Style: Hook,{preset.font_name},{HOOK_SIZE},&H00FFFFFF,&H00FFFFFF,&H00000000,"
        f"&H80000000,0,0,0,0,100,100,0,0,1,{HOOK_OUTLINE},2,8,90,90,{HOOK_TOP},1"
    )
    lines = ass.split("\n")
    index = next(i for i, line in enumerate(lines) if line.startswith("Style: "))
    lines.insert(index + 1, style)
    event = f"Dialogue: 2,{ass_time(0)},{ass_time(end)},Hook,,0,0,0,,{escape_ass(text)}"
    while lines and lines[-1] == "":
        lines.pop()
    lines += [event, ""]
    return "\n".join(lines)
