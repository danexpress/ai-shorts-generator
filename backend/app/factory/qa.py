"""Automatic QA of rendered variants, before anything reaches the review queue.

Checks (each recorded in `qa_results` as pass, fixed or fail with the reason):
- brief: the campaign's render rules (footage, length, 9:16, on-screen disclosure);
- duplicate: not near-identical to a clip of another campaign (posted or not);
- disclosure_ocr: the disclosure text is actually readable in the first seconds (OCR with
  Tesseract; without it, the render's burned-in record is checked instead);
- legibility: caption size, contrast and position, and the hook and disclosure bands,
  inside the platforms' UI safe zone and not overlapping;
- loudness: integrated loudness -14 LUFS (±1), true peak ≤ -1 dBTP; fixed in place with
  two-pass loudnorm (the video stream is copied, so the fingerprint is unchanged);
- black_silence: no black opening, no more than 1 s of black or 2 s of silence.

Fixable failures are fixed once: loudness in place, disclosure or legibility by
re-rendering (legibility with the default caption style). Anything else, or a second
failure, discards the variant with its reasons.
"""

import json
import logging
import re
import shutil
import subprocess
import tempfile
import time
from itertools import pairwise
from pathlib import Path

from sqlalchemy import or_, select

from ..campaigns import compliance
from ..campaigns.db_models import CampaignRecord, CampaignSourceRecord, ClipFingerprintRecord
from ..campaigns.gate import campaign_view, similar_renders
from ..captions import formats
from ..captions.chunking import ChunkOptions
from ..captions.presets import CANVAS, DEFAULT_PRESET, SAFE_ZONE, get_preset, max_text_width
from ..db_models import RenderRecord
from ..renderer import ffmpeg_path
from ..store import oid
from .db_models import QAResultRecord, VariantRecord

logger = logging.getLogger(__name__)
TARGET_LUFS, LUFS_TOLERANCE, TRUE_PEAK = -14.0, 1.0, -1.0
MIN_CAPTION_SIZE = 60  # px on the 1080x1920 canvas
MIN_CONTRAST = 4.5  # WCAG AA, text against its outline
MAX_BLACK, MAX_SILENCE, MAX_FIXES = 1.0, 2.0, 1
LEASE_MS = 15 * 60_000
RENDER_SIZES = {1080: (1080, 1920), 720: (720, 1280)}


def smart_inputs(db, render):
    """(EDL, faces, overlay sizes, caption snapshot) of the Smart Edit a render came from."""
    from ..smartedit.db_models import EditAssetRecord, EditRecord
    from ..smartedit.edl import EDL
    from ..smartedit.service import version_record

    edit = db.get(EditRecord, render.editId)
    record = version_record(db, edit, render.editVersion) if edit else None
    if record is None:
        return None
    edl = EDL.model_validate(record.edl)
    ids = [o.asset_id for o in edl.overlays]
    sizes = {
        a.id: (a.width or 16, a.height or 9)
        for a in db.scalars(select(EditAssetRecord).where(EditAssetRecord.id.in_(ids)))
    }
    return edl, edit.faces, sizes, render.captions


def check(name, status, detail, fix=None) -> dict:
    return {"check": name, "status": status, "detail": detail, "fix": fix}


# ---------- media measurements ----------


def run_ffmpeg(ffmpeg, args, timeout=600) -> str:
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostats", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return result.stderr


def measure_loudness(path: Path, ffmpeg: str) -> dict | None:
    log = run_ffmpeg(
        ffmpeg,
        [
            "-i",
            str(path),
            "-vn",
            "-af",
            f"loudnorm=I={TARGET_LUFS}:TP={TRUE_PEAK}:LRA=11:print_format=json",
            "-f",
            "null",
            "-",
        ],
    )
    found = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", log)
    if not found:
        return None
    data = json.loads(found[-1])
    try:
        return {key: float(value) for key, value in data.items() if key != "normalization_type"}
    except ValueError:  # "-inf" for silent audio
        return None


def normalize_loudness(path: Path, measured: dict, ffmpeg: str) -> bool:
    out = path.with_name(path.stem + ".loud" + path.suffix)
    loudnorm = (
        f"loudnorm=I={TARGET_LUFS}:TP={TRUE_PEAK}:LRA=11:measured_I={measured['input_i']}:"
        f"measured_TP={measured['input_tp']}:measured_LRA={measured['input_lra']}:"
        f"measured_thresh={measured['input_thresh']}:offset={measured['target_offset']}:linear=true"
    )
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0",
         "-c:v", "copy", "-af", loudnorm, "-ar", "48000", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out)],
        capture_output=True, text=True, timeout=600, check=False,
    )  # fmt: skip
    if result.returncode or not out.is_file() or out.stat().st_size == 0:
        out.unlink(missing_ok=True)
        return False
    out.replace(path)
    return True


def black_and_silence(path: Path, ffmpeg: str) -> dict:
    log = run_ffmpeg(
        ffmpeg,
        [
            "-i",
            str(path),
            "-vf",
            "blackdetect=d=0.3:pix_th=0.10",
            "-af",
            "silencedetect=noise=-50dB:d=1",
            "-f",
            "null",
            "-",
        ],
    )
    blacks = [
        (float(a), float(b)) for a, b in re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", log)
    ]
    silences = [float(d) for d in re.findall(r"silence_duration: ([\d.]+)", log)]
    # A silence still open at the end is reported only by its start.
    open_silence = re.findall(r"silence_start: ([\d.]+)", log)[len(silences) :]
    return {"black": blacks, "silence": silences, "open_silence": [float(s) for s in open_silence]}


def ocr_frames(path: Path, times: list[float], ffmpeg: str) -> list[str] | None:
    """Text Tesseract reads in the top third of each frame (None without Tesseract)."""
    tesseract = shutil.which("tesseract")
    if not tesseract:
        return None
    texts = []
    with tempfile.TemporaryDirectory(prefix="ocr-") as folder:
        for index, at in enumerate(times):
            image = Path(folder) / f"f{index}.png"
            subprocess.run(
                [ffmpeg, "-v", "error", "-y", "-ss", f"{at:.2f}", "-i", str(path), "-frames:v", "1",
                 "-vf", "crop=iw:ih*0.34:0:0,scale=iw*2:-1,format=gray", str(image)],
                capture_output=True, timeout=60, check=False,
            )  # fmt: skip
            if not image.is_file():
                texts.append("")
                continue
            result = subprocess.run(
                [tesseract, str(image), "stdout", "--psm", "6"],
                capture_output=True, text=True, timeout=60, check=False,
            )  # fmt: skip
            texts.append(result.stdout)
    return texts


def tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def disclosure_read(disclosure: str, texts: list[str]) -> int:
    """Frames whose OCR text contains every word of the disclosure, in order."""
    wanted = tokens(disclosure)
    found = 0
    for text in texts:
        words, at = tokens(text), 0
        for word in words:
            if at < len(wanted) and word == wanted[at]:
                at += 1
        found += at == len(wanted) and bool(wanted)
    return found


# ---------- legibility (exact, from the styles the render used) ----------


def luminance(hex_color: str) -> float:
    channels = [int(hex_color.lstrip("#")[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast(a: str, b: str) -> float:
    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def legibility(
    preset_id: str | None, has_captions: bool, has_hook: bool, has_disclosure: bool
) -> list[str]:
    """Problems with the caption, hook and disclosure layout (empty when legible)."""
    problems = []
    width, height = CANVAS
    top, bottom = SAFE_ZONE["top"], height - SAFE_ZONE["bottom"]
    bands = []
    if has_disclosure:
        band = (
            formats.DISCLOSURE_TOP,
            formats.DISCLOSURE_TOP + formats.DISCLOSURE_SIZE * 1.3 + 2 * formats.DISCLOSURE_BOX,
        )
        bands.append(("disclosure", band))
    if has_hook:
        band = (formats.HOOK_TOP, formats.HOOK_TOP + formats.HOOK_SIZE * 1.2 * formats.HOOK_LINES)
        bands.append(("hook", band))
    if has_captions:
        preset = get_preset(preset_id)
        if preset.font_size < MIN_CAPTION_SIZE:
            problems.append(
                f"Captions are {preset.font_size}px; use at least {MIN_CAPTION_SIZE}px."
            )
        if preset.outline < 2 or contrast(preset.text_color, preset.outline_color) < MIN_CONTRAST:
            problems.append("Caption text and outline don't contrast enough to read on any video.")
        middle = preset.position * height
        half = preset.font_size * preset.line_height * ChunkOptions().max_lines / 2
        bands.append(("captions", (middle - half, middle + half)))
    for name, (start, end) in bands:
        if start < top or end > bottom:
            problems.append(f"The {name} sit outside the platforms' safe zone ({top}–{bottom}px).")
    ordered = sorted(bands, key=lambda b: b[1][0])
    for (a, (_, a_end)), (b, (b_start, _)) in pairwise(ordered):
        if a_end > b_start:
            problems.append(f"The {a} overlap the {b}.")
    half_line = max_text_width() / 2
    if (
        width / 2 - half_line < SAFE_ZONE["left"]
        or width / 2 + half_line > width - SAFE_ZONE["right"]
    ):
        problems.append("Lines can reach under the platforms' side buttons.")
    return problems


# ---------- the QA runner ----------


class QARunner:
    def __init__(self, database, settings, clock=time.time, ocr=ocr_frames):
        self.database, self.settings, self.clock, self.ocr = database, settings, clock, ocr
        self.owner = oid("qa")[:40]

    def now(self):
        return int(self.clock() * 1000)

    def claim(self) -> str | None:
        now = self.now()
        with self.database.transaction() as db:
            variant = db.scalar(
                select(VariantRecord)
                .where(
                    VariantRecord.status == "rendered",
                    VariantRecord.qa_status.is_(None),
                    or_(VariantRecord.lease_until.is_(None), VariantRecord.lease_until <= now),
                )
                .order_by(VariantRecord.updated_at)
                .limit(1)
            )
            if variant is None:
                return None
            variant.qa_status = "checking"
            variant.lease_owner, variant.lease_until = self.owner, now + LEASE_MS
            return variant.id

    def run(self, limit: int | None = None) -> int:
        done = 0
        while limit is None or done < limit:
            variant_id = self.claim()
            if variant_id is None:
                break
            try:
                self.check_variant(variant_id)
            except Exception:  # never stop the queue on one bad clip
                logger.exception("QA crashed on variant %s", variant_id)
                self.finish(variant_id, [check("qa", "fail", "QA could not check this clip.")])
            done += 1
        return done

    def check_variant(self, variant_id) -> None:
        ffmpeg = ffmpeg_path(self.settings.ffmpeg_binary)
        with self.database.transaction() as db:
            variant = db.get(VariantRecord, variant_id)
            render = db.get(RenderRecord, variant.render_id)
            path = (self.settings.media_dir / "renders" / render.storedName).resolve()
            source = db.get(CampaignSourceRecord, variant.project_id)
            campaign = db.get(CampaignRecord, source.campaign_id) if source else None
            view = campaign_view(db, campaign) if campaign else None
            results = [self.brief(view, render, variant), self.duplicate(db, render, campaign)]
            disclosure = render.disclosure
            preset, has_captions = (render.captions or {}).get("preset"), bool(render.captions)
            smart = smart_inputs(db, render) if render.editId else None
        needs_disclosure = bool(view) and view["disclosure_placement"] in ("on_screen", "both")
        results.append(self.disclosure_ocr(path, disclosure, view, needs_disclosure, ffmpeg))
        # Smart Edit styles are checked against the real frames (subtitle_contrast below).
        problems = [] if smart else legibility(preset, has_captions, True, bool(disclosure))
        results.append(
            check("legibility", "fail", " ".join(problems), "rerender")
            if problems
            else check(
                "legibility",
                "pass",
                "Captions, hook and disclosure are readable and inside the safe zone.",
            )
        )
        results.append(self.loudness(path, ffmpeg))
        results.append(self.black_silence(path, ffmpeg, render.durationSec))
        if smart:
            from ..smartedit.quality import run_all

            results += run_all(path, ffmpeg, *smart)
        self.finish(variant_id, results)

    def brief(self, view, render, variant) -> dict:
        if view is None:
            return check("brief", "fail", "This footage no longer belongs to a campaign.")
        width, height = RENDER_SIZES.get(render.resolution, (None, None))
        clip = compliance.Clip(
            project_id=render.projectId,
            duration=render.durationSec,
            width=width,
            height=height,
            burn_disclosure=bool(render.disclosure),
        )
        failed = [
            r
            for r in compliance.check(view, set(view["sources"]), clip, "render")
            if r["status"] == "fail"
        ]
        if not failed:
            return check("brief", "pass", "Meets the campaign's render rules.")
        fixable = all(r["rule"] == "disclosure_on_screen" for r in failed)
        return check(
            "brief", "fail", " ".join(r["message"] for r in failed), "rerender" if fixable else None
        )

    def duplicate(self, db, render, campaign) -> dict:
        others = []
        for render_id in similar_renders(db, render.userId, render.id) - {render.id}:
            fingerprint = db.get(ClipFingerprintRecord, render_id)
            owner = db.get(CampaignSourceRecord, fingerprint.project_id) if fingerprint else None
            if owner and campaign and owner.campaign_id != campaign.id:
                other = db.get(CampaignRecord, owner.campaign_id)
                others.append(other.name if other else "another campaign")
        if others:
            return check(
                "duplicate",
                "fail",
                f'Near-identical to footage of "{others[0]}". A clip can only earn in one campaign.',
            )
        return check("duplicate", "pass", "Not near-identical to any other campaign's clips.")

    def disclosure_ocr(self, path, disclosure, view, needed, ffmpeg) -> dict:
        if not needed:
            return check("disclosure_ocr", "pass", "The brief needs no on-screen disclosure.")
        text = view["disclosure_text"]
        if not disclosure:
            return check("disclosure_ocr", "fail", f'"{text}" isn\'t burned in.', "rerender")
        end = min(disclosure["end"], view["disclosure_seconds"])
        times = [round(end * f, 2) for f in (0.15, 0.5, 0.85)]
        texts = self.ocr(path, times, ffmpeg)
        if texts is None:
            return check(
                "disclosure_ocr",
                "pass",
                f'"{text}" is burned in for {disclosure["end"]:g} s (OCR unavailable: install Tesseract to read it from the frames).',
            )
        seen = disclosure_read(text, texts)
        if seen >= 2:
            return check(
                "disclosure_ocr", "pass", f'"{text}" read on {seen} of {len(times)} early frames.'
            )
        return check(
            "disclosure_ocr",
            "fail",
            f'"{text}" was readable on only {seen} of {len(times)} frames in the first {end:g} s.',
            "rerender",
        )

    def loudness(self, path, ffmpeg) -> dict:
        measured = measure_loudness(path, ffmpeg)
        if measured is None:
            return check("loudness", "fail", "No measurable audio.")
        level, peak = measured["input_i"], measured["input_tp"]
        if abs(level - TARGET_LUFS) <= LUFS_TOLERANCE and peak <= TRUE_PEAK + 0.5:
            return check("loudness", "pass", f"{level:.1f} LUFS, peak {peak:.1f} dBTP.")
        if level < -60:
            return check("loudness", "fail", f"Almost silent ({level:.1f} LUFS).")
        if normalize_loudness(path, measured, ffmpeg):
            after = measure_loudness(path, ffmpeg)
            if after and abs(after["input_i"] - TARGET_LUFS) <= LUFS_TOLERANCE + 0.5:
                return check(
                    "loudness",
                    "fixed",
                    f"Normalized from {level:.1f} to {after['input_i']:.1f} LUFS.",
                )
        return check(
            "loudness", "fail", f"Couldn't bring {level:.1f} LUFS to {TARGET_LUFS:g} LUFS."
        )

    def black_silence(self, path, ffmpeg, duration) -> dict:
        found = black_and_silence(path, ffmpeg)
        black = sum(end - start for start, end in found["black"])
        silence = sum(found["silence"]) + sum(max(0.0, duration - s) for s in found["open_silence"])
        problems = []
        if any(start < 0.3 for start, _ in found["black"]):
            problems.append("It opens on a black frame.")
        if black > MAX_BLACK:
            problems.append(f"{black:.1f} s of black frames.")
        if silence > MAX_SILENCE:
            problems.append(f"{silence:.1f} s of silence.")
        if problems:
            return check("black_silence", "fail", " ".join(problems))
        return check("black_silence", "pass", "No black frames or long silences.")

    def finish(self, variant_id, results) -> None:
        now = self.now()
        with self.database.transaction() as db:
            variant = db.get(VariantRecord, variant_id)
            if variant is None:
                return
            for result in results:
                db.add(
                    QAResultRecord(
                        id=oid("qar"),
                        variant_id=variant.id,
                        render_id=variant.render_id,
                        check=result["check"],
                        status=result["status"],
                        detail=result["detail"][:1000],
                        created_at=now,
                    )
                )
            failed = [r for r in results if r["status"] == "fail"]
            fixes = {r["fix"] for r in failed}
            variant.lease_owner = variant.lease_until = None
            variant.updated_at = now
            if not failed:
                variant.qa_status, variant.qa_reasons = "passed", []
            elif fixes == {"rerender"} and (variant.qa_fixes or 0) < MAX_FIXES:
                # Fixable once: render again (legibility with the default caption style).
                if any(r["check"] == "legibility" for r in failed):
                    variant.caption_preset = DEFAULT_PRESET
                discard_render(db, self.settings, variant.render_id)
                variant.status, variant.render_id, variant.attempts = "queued", None, 0
                variant.qa_status, variant.qa_fixes = None, (variant.qa_fixes or 0) + 1
                variant.qa_reasons = [r["detail"] for r in failed]
            else:
                variant.qa_status = "discarded"
                variant.qa_reasons = [r["detail"] for r in failed]


def discard_render(db, settings, render_id) -> None:
    """Delete a render that failed QA (never reviewed or posted) and its fingerprint."""
    render = db.get(RenderRecord, render_id) if render_id else None
    if render is None:
        return
    root = (settings.media_dir / "renders").resolve()
    path = (root / render.storedName).resolve()
    if path.parent == root:
        path.unlink(missing_ok=True)
    fingerprint = db.get(ClipFingerprintRecord, render_id)
    if fingerprint:
        db.delete(fingerprint)
    db.delete(render)
