"""Brief compliance rules for one clip against its campaign.

Pure functions: every rule returns pass, fail (blocks rendering or posting) or manual
(needs the creator's judgement, e.g. banned styles). Messages say exactly what is wrong.
"""

import re
from dataclasses import dataclass

ASPECT = 9 / 16
PLATFORM_NAMES = {"youtube": "YouTube", "tiktok": "TikTok", "x": "X", "instagram": "Instagram"}


@dataclass
class Clip:
    """What is known about the clip being checked."""

    project_id: str
    duration: float
    width: int | None = None  # set for a render
    height: int | None = None
    disclosure: dict | None = None  # burned-in overlay {text, start, end}
    burn_disclosure: bool = False  # before render: the overlay is requested


def rule(name, ok, message, manual=False):
    return {
        "rule": name,
        "status": "manual" if manual else ("pass" if ok else "fail"),
        "message": message,
    }


def fmt(seconds):
    return f"{seconds:g} s"


def normalise_link(link: str) -> str:
    link = link.strip().lower()
    link = re.sub(r"^https?://", "", link)
    link = re.sub(r"^www\.", "", link)
    return link.rstrip("/")


def caption_has(caption: str, needle: str, kind: str) -> bool:
    text = caption.lower()
    if kind == "hashtag":
        return re.search(re.escape(needle.lower()) + r"(?![\w])", text) is not None
    if kind == "mention":
        return re.search(re.escape(needle.lower()) + r"(?![\w.])", text) is not None
    if kind == "link":
        wanted = normalise_link(needle)
        found = [
            normalise_link(u) for u in re.findall(r"(?:https?://)?[\w.-]+\.[a-z]{2,}\S*", text)
        ]
        return any(u == wanted or u.startswith((wanted + "/", wanted + "?")) for u in found)
    return needle.lower() in text


def check(campaign: dict, sources: set[str], clip: Clip, stage: str, platform=None, caption=None):
    """Rules for `clip` at `stage` ("render" or "post"). `campaign` is a CampaignView dict."""
    results = []

    belongs = clip.project_id in sources
    results.append(
        rule(
            "source",
            belongs,
            "The source video is this campaign's footage."
            if belongs
            else "The source video isn't one of this campaign's sources. Add it to the campaign first.",
        )
    )

    low, high = campaign.get("min_seconds"), campaign.get("max_seconds")
    too_short = low is not None and clip.duration < low
    too_long = high is not None and clip.duration > high
    bounds = (
        f"{fmt(low)}–{fmt(high)}"
        if low is not None and high is not None
        else f"at least {fmt(low)}"
        if low is not None
        else f"at most {fmt(high)}"
        if high is not None
        else "any length"
    )
    results.append(
        rule(
            "length",
            not too_short and not too_long,
            f"The clip is {fmt(round(clip.duration, 1))}; the brief allows {bounds}."
            + (" Lengthen it." if too_short else " Shorten it." if too_long else ""),
        )
    )

    if clip.width and clip.height:
        vertical = abs(clip.width / clip.height - ASPECT) < 0.01
        results.append(
            rule(
                "aspect_ratio",
                vertical,
                f"The render is {clip.width}×{clip.height}"
                + (" (9:16)." if vertical else ", not 9:16 vertical."),
            )
        )
    else:
        results.append(
            rule("aspect_ratio", True, "Renders are 9:16 vertical (1080×1920 or 720×1280).")
        )

    placement = campaign.get("disclosure_placement", "none")
    text = campaign.get("disclosure_text") or ""
    if placement in ("on_screen", "both"):
        seconds = campaign.get("disclosure_seconds", 3)
        if stage == "render":
            results.append(
                rule(
                    "disclosure_on_screen",
                    clip.burn_disclosure,
                    f'"{text}" will be burned in for the first {fmt(seconds)}.'
                    if clip.burn_disclosure
                    else f'The brief needs "{text}" on screen in the first {fmt(seconds)}. Turn on "Burn in disclosure".',
                )
            )
        else:
            overlay = clip.disclosure or {}
            shown = (
                overlay.get("text", "").strip().lower() == text.strip().lower()
                and overlay.get("start", 99) <= 0.05
                and overlay.get("end", 0) >= min(seconds, clip.duration) - 0.05
            )
            results.append(
                rule(
                    "disclosure_on_screen",
                    shown,
                    f'"{text}" is on screen from 0 s to {fmt(round(overlay.get("end", 0), 2))}.'
                    if shown
                    else f'This render doesn\'t show "{text}" for the first {fmt(seconds)}. Render it again with "Burn in disclosure".',
                )
            )

    if stage == "post":
        allowed = campaign.get("allowed_platforms") or []
        if platform:
            ok = not allowed or platform in allowed
            names = ", ".join(PLATFORM_NAMES[p] for p in allowed) or "any platform"
            results.append(
                rule(
                    "platform",
                    ok,
                    f"{PLATFORM_NAMES[platform]} is allowed."
                    if ok
                    else f"{PLATFORM_NAMES[platform]} isn't allowed; the brief allows {names}.",
                )
            )
        else:
            results.append(rule("platform", False, "Choose the platform you'll post to."))

        caption = caption or ""
        checks = [
            ("required_text", "text", "text"),
            ("required_hashtags", "hashtag", "hashtag"),
            ("required_mentions", "mention", "mention"),
            ("required_links", "link", "link"),
        ]
        for field, kind, label in checks:
            wanted = campaign.get(field) or []
            if not wanted:
                continue
            missing = [w for w in wanted if not caption_has(caption, w, kind)]
            results.append(
                rule(
                    field,
                    not missing,
                    f"The caption has every required {label}."
                    if not missing
                    else f"The caption is missing required {label}: "
                    + ", ".join(f'"{m}"' for m in missing)
                    + ".",
                )
            )
        if placement in ("caption", "both"):
            present = bool(text) and text.lower() in caption.lower()
            results.append(
                rule(
                    "disclosure_caption",
                    present,
                    f'The caption includes the disclosure "{text}".'
                    if present
                    else f'The caption is missing the disclosure "{text}".',
                )
            )
        status = campaign.get("status")
        results.append(
            rule(
                "campaign_status",
                status == "active",
                "The campaign is active."
                if status == "active"
                else f"The campaign is {status}; set it to active before posting.",
            )
        )
        if campaign.get("pre_approval"):
            results.append(
                rule(
                    "pre_approval",
                    True,
                    "This campaign needs pre-approval: submit the clip for approval before posting.",
                    manual=True,
                )
            )

    if campaign.get("banned_styles"):
        results.append(
            rule(
                "banned_styles",
                True,
                "Check the clip avoids: " + campaign["banned_styles"],
                manual=True,
            )
        )
    return results
