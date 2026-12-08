"""Where subtitles go: inside each platform's safe zone, clear of faces and overlays.

Safe zones are the parts of a 1080x1920 frame the apps don't cover with their own UI
(top tabs, the caption and sound row at the bottom, the action buttons on the right).
The values are approximate, from each app's current layout; "any" uses the union, so a
Short is safe on all three.

With placement "auto", each caption line tries its preferred height (the style's), then
high, then the middle, and takes the first that doesn't cover a face or an overlay
showing at the same time. Faces come from the edit's face tracking, mapped through each
shot's crop; overlays from the EDL. A full-screen cutaway isn't avoided: there is no
face under it and captions are meant to sit over B-roll.
"""

from dataclasses import dataclass

from .compile import crop_box, even
from .edl import EDL, CutMap

CANVAS = (1080, 1920)
SAFE_ZONES = {
    "shorts": {"top": 240, "bottom": 480, "left": 60, "right": 170},
    "tiktok": {"top": 220, "bottom": 460, "left": 60, "right": 160},
    "reels": {"top": 220, "bottom": 520, "left": 60, "right": 150},
}
SAFE_ZONES["any"] = {
    side: max(zone[side] for zone in SAFE_ZONES.values())
    for side in ("top", "bottom", "left", "right")
}
HIGH, MIDDLE = 0.30, 0.50
MARGIN = 24  # px kept between a caption and what it avoids


@dataclass(frozen=True)
class Rect:
    x0: float
    y0: float
    x1: float
    y1: float

    def hits(self, other: "Rect") -> bool:
        return (
            self.x0 < other.x1 + MARGIN
            and other.x0 < self.x1 + MARGIN
            and self.y0 < other.y1 + MARGIN
            and other.y0 < self.y1 + MARGIN
        )


def zone(platform: str) -> dict:
    return SAFE_ZONES.get(platform, SAFE_ZONES["any"])


def clamp_y(y: float, height: float, platform: str) -> float:
    """Keep a caption block centred at y (height px tall) inside the safe zone."""
    z = zone(platform)
    top, bottom = z["top"] + height / 2, CANVAS[1] - z["bottom"] - height / 2
    return max(top, min(bottom, y)) if top <= bottom else (z["top"] + CANVAS[1] - z["bottom"]) / 2


def max_width(platform: str) -> float:
    z = zone(platform)
    centre = CANVAS[0] / 2
    return 2 * min(centre - z["left"], CANVAS[0] - z["right"] - centre)


def face_rects(edl: EDL, faces: dict | None, start: float, end: float) -> list[Rect]:
    """Faces on screen between output times start and end, in canvas pixels."""
    samples = (faces or {}).get("samples") or []
    width, height = edl.source.width, edl.source.height
    if not samples or not width or not height:
        return []
    cut_map = CutMap(edl.segments)
    by_segment: dict[str, list] = {}
    for shot in edl.shots:
        by_segment.setdefault(shot.segment, []).append(shot)
    rects = []
    for sample in samples:
        for seg_id, seg_start, seg_end, out in cut_map.pieces:
            if not seg_start <= sample["t"] <= seg_end:
                continue
            t_out = out + sample["t"] - seg_start
            if not start - 0.1 <= t_out <= end + 0.1:
                continue
            shots = [
                s for s in by_segment.get(seg_id, []) if s.at <= sample["t"] - seg_start + 1e-6
            ]
            framing = shots[-1].framing if shots else None
            zoom, cx, cy = (framing.zoom, framing.cx, framing.cy) if framing else (1.0, 0.5, 0.5)
            halves = [(0, CANVAS[1], cx, cy)]
            if framing is not None and framing.target == "split":
                half = even(CANVAS[1] / 2)
                halves = [
                    (0, half, cx, cy),
                    (half, CANVAS[1] - half, framing.cx2 or 0.5, framing.cy2 or cy),
                ]
            for top, span, hx, hy in halves:
                w, h, x, y = crop_box(width, height, CANVAS[0] / span, zoom, hx, hy)
                for face in sample["faces"]:
                    fx, fy = face["cx"] * width, face["cy"] * height
                    if not (x <= fx <= x + w and y <= fy <= y + h):
                        continue
                    scale = CANVAS[0] / w
                    px, py = (fx - x) * scale, top + (fy - y) * scale
                    half_w, half_h = face["w"] * width * scale / 2, face["h"] * height * scale / 2
                    rects.append(Rect(px - half_w, py - half_h, px + half_w, py + half_h))
    return rects


def overlay_rects(
    edl: EDL, sizes: dict[str, tuple[int, int]], start: float, end: float
) -> list[Rect]:
    """Inset overlays (picture-in-picture, cards) on screen between start and end."""
    rects = []
    canvas_w, canvas_h = CANVAS
    for overlay in edl.overlays:
        if overlay.style == "cutaway" or overlay.end <= start or overlay.start >= end:
            continue
        asset_w, asset_h = sizes.get(overlay.asset_id) or (16, 9)
        width = canvas_w * (0.46 if overlay.style == "pip" else 0.84)
        h = width * asset_h / max(1, asset_w)
        x = {"top_left": canvas_w * 0.05, "top_right": canvas_w * 0.95 - width}.get(
            overlay.position, (canvas_w - width) / 2
        )
        y = {"center": (canvas_h - h) / 2, "bottom": canvas_h * 0.60}.get(
            overlay.position, canvas_h * 0.14
        )
        rects.append(Rect(x, y, x + width, y + h))
    return rects


def place(
    preferred: float,
    placement: str,
    block_w: float,
    block_h: float,
    platform: str,
    blockers: list[Rect],
) -> tuple[float, bool]:
    """(y centre for a caption block, whether it is clear of every blocker)."""
    heights = {"low": preferred, "middle": CANVAS[1] * MIDDLE, "high": CANVAS[1] * HIGH}
    order = ["low", "high", "middle"] if placement == "auto" else [placement]
    first = None
    for name in order:
        y = clamp_y(heights[name], block_h, platform)
        box = Rect(
            (CANVAS[0] - block_w) / 2, y - block_h / 2, (CANVAS[0] + block_w) / 2, y + block_h / 2
        )
        if first is None:
            first = y
        if not any(box.hits(b) for b in blockers):
            return y, True
    return first, not blockers
