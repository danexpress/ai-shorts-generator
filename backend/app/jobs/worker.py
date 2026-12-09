"""Processing worker for real transcription and analysis: run with `make worker`.

Jobs are claimed with a lease so several workers (or a restarted one) never run the
same stage twice. Slow work (Whisper) runs outside database transactions; the
worker renews its lease while decoding and abandons the stage when the job is
canceled or deleted meanwhile.
"""

import logging
import os
import signal
import time

from sqlalchemy import or_, select

from ..config import Settings
from ..database import Database
from ..db_models import JobRecord, ProjectRecord, TranscriptRecord, UploadRecord
from ..highlights import (
    PROMPT_VERSION,
    HighlightFailed,
    LLMUnavailable,
    NoHighlights,
    build_model,
    find_highlights,
)
from ..ops import init_alerts
from ..renderer import RendererUnavailable, ffmpeg_path
from ..startup import check_startup
from ..store import Store, oid
from ..story.worker import StoryWorker
from ..transcription import (
    TranscriptionError,
    build_transcriber,
    load_or_transcribe,
    source_digest,
    to_segments,
)

logger = logging.getLogger(__name__)


class Abandoned(Exception):
    """The job stopped belonging to this worker (canceled, deleted or lease lost)."""


class ProcessingWorker:
    def __init__(
        self,
        database,
        settings,
        transcriber=None,
        clock=time.time,
        highlight_model=None,
        mining_models=None,
    ):
        self.database, self.settings, self.clock = database, settings, clock
        self._transcriber = transcriber
        # Factory for a fresh highlight model per job (usage is tracked per job).
        self.highlight_model = highlight_model or (lambda: build_model(settings))
        # Factory for the (cheap, strong) moment-mining models of a Clip Factory source.
        self.mining_models = mining_models or (lambda: _mining_models(settings))
        self.owner = oid("pworker")[:40]
        self.heartbeat_seconds = 15

    @property
    def transcriber(self):
        if self._transcriber is None:
            self._transcriber = build_transcriber(self.settings)
        return self._transcriber

    def now(self):
        return int(self.clock() * 1000)

    def store(self, db):
        return Store(db, self.settings, self.clock)

    def claim(self):
        now = self.now()
        with self.database.transaction() as db:
            job = db.scalar(
                select(JobRecord)
                .where(
                    JobRecord.state == "running",
                    or_(JobRecord.leaseUntil.is_(None), JobRecord.leaseUntil <= now),
                )
                .order_by(JobRecord.queuedAt, JobRecord.id)
                .limit(1)
            )
            if job is None:
                return None
            job.leaseOwner = self.owner
            job.leaseUntil = now + self.settings.job_lease_seconds * 1000
            return job.id, job.stages[job.index]

    def run_once(self) -> bool:
        claimed = self.claim()
        if not claimed:
            return False
        job_id, stage = claimed
        try:
            if stage == "transcribing":
                self.transcribe(job_id)
            else:
                self.analyze(job_id)
        except Abandoned:
            logger.info("Job %s was canceled or reassigned; result discarded", job_id)
        except Exception:
            # One bad job must never stop the worker: fail it (retryable) and move on.
            logger.exception("Unexpected error in %s stage of job %s", stage, job_id)
            code = "TRANSCRIPTION_FAILED" if stage == "transcribing" else "ANALYSIS_FAILED"
            self.fail(job_id, stage, code)
        return True

    def owned_job(self, db, job_id, stage) -> JobRecord:
        job = db.get(JobRecord, job_id)
        if (
            job is None
            or job.state != "running"
            or job.leaseOwner != self.owner
            or job.stages[job.index] != stage
        ):
            raise Abandoned
        return job

    def fail(self, job_id, stage, code):
        try:
            with self.database.transaction() as db:
                job = self.owned_job(db, job_id, stage)
                self.store(db).fail_stage(
                    job, db.get(ProjectRecord, job.projectId), code, self.now()
                )
        except Abandoned:
            pass

    def transcribe(self, job_id):
        with self.database.transaction() as db:
            job = self.owned_job(db, job_id, "transcribing")
            upload = db.scalar(select(UploadRecord).where(UploadRecord.projectId == job.projectId))
            root = (self.settings.media_dir / "sources").resolve()
            source = (root / upload.storedName).resolve() if upload and upload.storedName else None
        if source is None or source.parent != root or not source.is_file():
            logger.warning("Job %s has no source file to transcribe", job_id)
            return self.fail(job_id, "transcribing", "TRANSCRIPTION_FAILED")

        last_beat = [0.0]

        def heartbeat(fraction):
            if time.monotonic() - last_beat[0] < self.heartbeat_seconds:
                return
            last_beat[0] = time.monotonic()
            with self.database.transaction() as db:
                job = self.owned_job(db, job_id, "transcribing")
                job.leaseUntil = self.now() + self.settings.job_lease_seconds * 1000
                job.stageProgress = round(fraction, 3)

        try:
            digest = source_digest(source)
            result, digest, cached = load_or_transcribe(
                source, self.settings.media_dir, self.transcriber, heartbeat, digest
            )
        except Abandoned:
            raise
        except (TranscriptionError, OSError):
            logger.exception("Transcription failed for job %s", job_id)
            return self.fail(job_id, "transcribing", "TRANSCRIPTION_FAILED")

        segments = to_segments(result)
        with self.database.transaction() as db:
            job = self.owned_job(db, job_id, "transcribing")
            p = db.get(ProjectRecord, job.projectId)
            store = self.store(db)
            existing = db.get(TranscriptRecord, p.id)
            if existing is not None:
                db.delete(existing)
                db.flush()
            db.add(
                TranscriptRecord(
                    projectId=p.id,
                    language=result["language"] or "en",
                    revision=1,
                    userCorrected=False,
                    segments=segments,
                    sourceDigest=digest,
                )
            )
            p.update(language=result["language"] or "en", transcriptRevision=1)
            store.charge(p, job, p.durationSec)
            if not segments:
                # Silence, music only, or no intelligible speech: no captions or highlights.
                logger.info("No speech found for project %s", p.id)
                store.fail_stage(job, p, "NO_SPEECH", self.now())
            else:
                store.stage_done(job, p, self.now())
        logger.info(
            "Job %s transcribed (%d segments, cached=%s, %.1fs)",
            job_id,
            len(segments),
            cached,
            result.get("transcriptionSeconds", 0),
        )

    def analyze(self, job_id):
        from ..factory.pipeline import is_factory_project, mine_job

        with self.database.transaction() as db:
            job = self.owned_job(db, job_id, "analyzing")
            factory = is_factory_project(db, job.projectId)
        if factory:  # watched-folder footage: Clip Factory moment mining
            return mine_job(self, job_id)
        if self.settings.highlight_model == "demo":
            return self.demo_analyze(job_id)
        started = time.monotonic()
        with self.database.transaction() as db:
            job = self.owned_job(db, job_id, "analyzing")
            p = db.get(ProjectRecord, job.projectId)
            transcript = db.get(TranscriptRecord, p.id)
            segments, params, duration = transcript.segments, dict(job.params), p.durationSec
            upload = db.scalar(select(UploadRecord).where(UploadRecord.projectId == p.id))
            source = upload.storedName if upload else None
            user_id = p.userId
        llm = self.highlight_model()
        try:
            signals = self.signals(source) if self.settings.highlight_signals else None
            highlights = find_highlights(segments, duration, params, llm, self.settings, signals)
        except NoHighlights as exc:
            logger.info("Job %s has no highlights: %s", job_id, exc)
            return self.fail(job_id, "analyzing", "NO_HIGHLIGHTS")
        except (HighlightFailed, LLMUnavailable) as exc:
            logger.warning("Highlight detection failed for job %s: %s", job_id, exc)
            return self.fail(job_id, "analyzing", "ANALYSIS_FAILED")
        finally:  # tokens are spent whether or not the answer was usable
            self.record_tokens(user_id, llm)
        clips = [
            {
                "start": h["start"],
                "end": h["end"],
                "duration": round(h["end"] - h["start"], 1),
                "hook": h["hook"],
                "scores": None,
                "combined": round(h["score"] * 10),
                "reason": h["reason"],
                "tags": [],
                **({"signals": h["signals"]} if "signals" in h else {}),
            }
            for h in highlights
        ]
        with self.database.transaction() as db:
            job = self.owned_job(db, job_id, "analyzing")
            p = db.get(ProjectRecord, job.projectId)
            store = self.store(db)
            store.save_run(p, params, clips, PROMPT_VERSION, self.settings.highlight_model)
            store.stage_done(job, p, self.now())
        logger.info(
            "Job %s analyzed in %.1fs: %d highlight(s); LLM %s",
            job_id,
            time.monotonic() - started,
            len(clips),
            llm.usage.summary() if hasattr(llm, "usage") else "n/a",
        )

    def record_tokens(self, user_id, llm):
        """Store this job's model token usage for the creator. Never fails the job."""
        from ..ai_usage import record_tokens

        try:
            with self.database.transaction() as db:
                record_tokens(db, user_id, "highlights", getattr(llm, "usage", None), self.now())
        except Exception:  # accounting must not turn a finished analysis into a failure
            logger.exception("Could not record AI token usage for user %s", user_id)

    def signals(self, stored_name):
        from ..highlights.signals import extract

        root = (self.settings.media_dir / "sources").resolve()
        source = (root / stored_name).resolve() if stored_name else None
        if source is None or source.parent != root or not source.is_file():
            return None
        try:
            return extract(source, ffmpeg_path(self.settings.ffmpeg_binary))
        except (RendererUnavailable, OSError):
            logger.warning("Signals unavailable; ranking by transcript only")
            return None

    def demo_analyze(self, job_id):
        started = time.monotonic()
        try:
            with self.database.transaction() as db:
                job = self.owned_job(db, job_id, "analyzing")
                p = db.get(ProjectRecord, job.projectId)
                store = self.store(db)
                store.analyze(p, job.params)
                store.stage_done(job, p, self.now())
        except Abandoned:
            raise
        except Exception:
            logger.exception("Analysis failed for job %s", job_id)
            return self.fail(job_id, "analyzing", "ANALYSIS_FAILED")
        logger.info("Job %s analyzed in %.1fs", job_id, time.monotonic() - started)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    settings = Settings()
    database = Database(settings.database_url)
    database.initialize()
    check_startup(database, settings)
    init_alerts(settings, "worker")
    stories = StoryWorker(database, settings)
    from ..smartedit.service import SmartEditRunner

    # Smart Edit word timing; with demo processing there is no real media to align.
    demo = settings.processing_mode == "demo"
    edits = SmartEditRunner(database, settings, aligner=False if demo else None)
    if settings.processing_mode == "demo":
        # The API simulates video processing; only Story Mode voices run here.
        logger.info("PROCESSING_MODE=demo: video processing is simulated by the API")
        worker = None
    else:
        worker = ProcessingWorker(database, settings)
        logger.info("Transcription: %s", worker.transcriber.key)
    if (
        worker
        and settings.highlight_model != "demo"
        and not settings.highlight_model.startswith("openai:")
        and not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
    ):
        logger.warning(
            "No ANTHROPIC_API_KEY set: highlight detection will fail unless an `ant auth login` "
            "profile exists. Set the key, or HIGHLIGHT_MODEL=demo to use the demo analyzer."
        )
    if worker and settings.highlight_model.startswith("openai:") and not settings.openai_api_key:
        logger.warning("No OPENAI_API_KEY set: highlight detection with OpenAI will fail.")
    running = True

    def stop(*args):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    logger.info(
        "Processing worker started (Whisper %s, Story voice %s)",
        settings.whisper_model,
        settings.story_tts_provider,
    )
    try:
        while running:
            # Video jobs first; then Smart Edit timing, then a story voice.
            if not ((worker and worker.run_once()) or edits.run_once() or stories.run_once()):
                time.sleep(1)
    finally:
        database.dispose()


if __name__ == "__main__":
    main()


def _mining_models(settings):
    from ..factory.pipeline import mining_models

    return mining_models(settings)
