"""Caption tracks: derived from the stored transcript, saved once a creator edits them."""

from ..db_models import AnalysisRunRecord, CaptionTrackRecord, ProjectRecord
from ..errors import ApiError
from .chunking import CaptionEditError, ChunkOptions, build_chunks, normalize_chunks
from .formats import build_ass, build_srt
from .presets import DEFAULT_PRESET, PRESETS, get_preset


def current_clip(store, project: ProjectRecord, clip_id: str) -> dict:
    if not project.currentRunId:
        raise ApiError("INVALID_STATE", "Project suggestions must be ready first.", 409)
    clip = next((c for c in store.run(project.currentRunId)["clips"] if c["id"] == clip_id), None)
    if not clip:
        raise ApiError("NOT_FOUND", "Choose a clip from the current suggestions.", 404)
    return clip


def derive_chunks(transcript: dict, clip: dict, keep_fillers: bool) -> list[dict]:
    options = ChunkOptions(remove_fillers=not keep_fillers)
    return build_chunks(transcript["segments"], clip["start"], clip["end"], options)


def track_view(store, project: ProjectRecord, clip: dict) -> dict:
    transcript = store.transcript(project)
    saved = store.db.get(CaptionTrackRecord, (project.id, clip["id"]))
    if saved:
        preset, keep_fillers, edited = saved.preset, saved.keepFillers, saved.edited
        chunks, revision = saved.chunks, saved.transcriptRevision
    else:
        preset, keep_fillers, edited = DEFAULT_PRESET, False, False
        chunks = derive_chunks(transcript, clip, keep_fillers)
        revision = transcript["revision"]
    return {
        "projectId": project.id,
        "clipId": clip["id"],
        "clipStart": clip["start"],
        "clipEnd": clip["end"],
        "preset": preset if preset in PRESETS else DEFAULT_PRESET,
        "keepFillers": keep_fillers,
        "edited": edited,
        # The transcript was corrected after these captions were saved.
        "stale": revision != transcript["revision"],
        "transcriptRevision": revision,
        "chunks": chunks,
    }


def save_track(store, project: ProjectRecord, clip: dict, edit) -> dict:
    if edit.preset is not None and edit.preset not in PRESETS:
        raise ApiError("INVALID_INPUT", "Choose one of the available caption styles.", 422)
    view = track_view(store, project, clip)
    transcript = store.transcript(project)
    preset = edit.preset or view["preset"]
    keep_fillers = view["keepFillers"] if edit.keepFillers is None else edit.keepFillers
    if edit.chunks is not None:
        try:
            chunks = normalize_chunks(
                [c.model_dump() for c in edit.chunks],
                clip["start"],
                clip["end"],
                ChunkOptions().min_duration,
            )
        except CaptionEditError as exc:
            raise ApiError("INVALID_INPUT", str(exc), 422)
        edited, revision = True, view["transcriptRevision"]
    elif edit.reset or keep_fillers != view["keepFillers"]:
        if view["edited"] and not edit.reset:
            raise ApiError(
                "CAPTIONS_EDITED",
                "Changing filler words rebuilds the captions. Reset them to continue.",
                409,
            )
        chunks = derive_chunks(transcript, clip, keep_fillers)
        edited, revision = False, transcript["revision"]
    else:
        chunks, edited, revision = view["chunks"], view["edited"], view["transcriptRevision"]
    record = store.db.get(CaptionTrackRecord, (project.id, clip["id"]))
    if record is None:
        record = CaptionTrackRecord(projectId=project.id, clipId=clip["id"])
        store.db.add(record)
    record.update(
        preset=preset,
        keepFillers=keep_fillers,
        edited=edited,
        transcriptRevision=revision,
        chunks=chunks,
        updatedAt=store.now(),
    )
    store.db.flush()
    return track_view(store, project, clip)


def render_captions(view: dict, preset_id: str | None = None) -> tuple[str, dict] | None:
    """ASS text and a snapshot to store with the render, or None without speech."""
    if not view["chunks"]:
        return None
    preset = get_preset(preset_id or view["preset"])
    snapshot = {"preset": preset.id, "clipStart": view["clipStart"], "chunks": view["chunks"]}
    return build_ass(view["chunks"], preset, view["clipStart"]), snapshot


def exports(snapshot: dict) -> dict[str, tuple[str, str]]:
    """{kind: (mime type, content)} for a render's caption snapshot."""
    preset = get_preset(snapshot["preset"])
    return {
        "srt": ("application/x-subrip", build_srt(snapshot["chunks"], snapshot["clipStart"])),
        "ass": ("text/x-ssa", build_ass(snapshot["chunks"], preset, snapshot["clipStart"])),
    }


# A Short must be at least this long; YouTube Shorts allow up to three minutes.
MIN_CLIP_SECONDS = 3.0
MAX_CLIP_SECONDS = 180.0


def adjust_clip(store, project: ProjectRecord, clip_id: str, edit) -> dict:
    """Move a suggested clip's start/end (or restore the AI's timing) and rebuild its
    captions from the transcript for the new range."""
    run = store.db.get(AnalysisRunRecord, project.currentRunId or "")
    if run is None:
        raise ApiError("INVALID_STATE", "Project suggestions must be ready first.", 409)
    clips = [dict(c) for c in run.clips]
    clip = next((c for c in clips if c["id"] == clip_id), None)
    if clip is None:
        raise ApiError("NOT_FOUND", "Choose a clip from the current suggestions.", 404)
    ai_start, ai_end = clip.get("aiStart", clip["start"]), clip.get("aiEnd", clip["end"])
    start, end = (ai_start, ai_end) if edit.reset else (edit.start, edit.end)
    if start is None or end is None:
        raise ApiError("INVALID_INPUT", "Send both a start and an end time.", 422)
    start, end = round(max(0.0, start), 2), round(min(end, project.durationSec or end), 2)
    if end - start < MIN_CLIP_SECONDS:
        raise ApiError(
            "INVALID_INPUT", f"A clip must be at least {MIN_CLIP_SECONDS:g} seconds long.", 422
        )
    if end - start > MAX_CLIP_SECONDS:
        raise ApiError(
            "INVALID_INPUT", f"A clip can be at most {MAX_CLIP_SECONDS:g} seconds long.", 422
        )
    saved = store.db.get(CaptionTrackRecord, (project.id, clip_id))
    moved = (start, end) != (clip["start"], clip["end"])
    if moved and saved and saved.edited and not edit.resetCaptions:
        raise ApiError(
            "CAPTIONS_EDITED",
            "Changing the clip length rebuilds its captions and replaces your caption edits.",
            409,
        )
    clip.update(start=start, end=end, duration=round(end - start, 2))
    if (start, end) == (ai_start, ai_end):
        clip.pop("aiStart", None), clip.pop("aiEnd", None)
    else:
        clip.update(aiStart=ai_start, aiEnd=ai_end)
    run.clips = clips  # a new list, so SQLAlchemy saves the JSON column
    if moved and saved:
        transcript = store.transcript(project)
        saved.update(
            edited=False,
            transcriptRevision=transcript["revision"],
            chunks=derive_chunks(transcript, clip, saved.keepFillers),
            updatedAt=store.now(),
        )
    store.db.flush()
    return {"clip": clip, "captions": track_view(store, project, clip)}
