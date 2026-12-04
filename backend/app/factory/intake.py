"""Watched-folder intake: new videos in a campaign's folder become its footage.

A file is identified by its content hash, so it is imported (and transcribed) once, even
when renamed, copied to another folder or re-uploaded to a bucket. Each import is
measured with the same ffprobe check as uploads, counted against processing minutes,
added to its campaign's footage and queued for transcription and moment mining. Only one
processing job runs per creator at a time; the rest wait and start as it finishes.

Local folders must live under WATCH_FOLDER_ROOT (never inside MEDIA_DIR), so a folder
can't be pointed at other people's media or system files. S3/Spaces credentials come
from the standard AWS environment variables.
"""

import hashlib
import logging
import mimetypes
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select

from ..campaigns.db_models import CampaignRecord, CampaignSourceRecord
from ..db_models import ProjectRecord, UserRecord
from ..errors import ApiError
from ..media_probe import probe_source
from ..models import Guidance, UploadRequest
from ..store import Store, oid
from .db_models import SourceFileRecord, WatchFolderRecord
from .guard import budget_open

logger = logging.getLogger(__name__)
VIDEO_SUFFIXES = {".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}
SETTLE_SECONDS = 10  # a file still being copied is left for the next scan


@dataclass
class FoundFile:
    name: str
    size: int
    modified: float
    path: Path | None = None  # local file
    key: str | None = None  # S3 object key
    etag: str | None = None


class LocalFolder:
    def __init__(self, record, settings):
        self.root = resolve_local(record.path, settings)

    def list(self):
        for path in sorted(self.root.rglob("*")):
            if (
                path.is_file()
                and path.suffix.lower() in VIDEO_SUFFIXES
                and not path.name.startswith(".")
            ):
                stat = path.stat()
                yield FoundFile(path.name, stat.st_size, stat.st_mtime, path=path)

    def fetch(self, found, workdir):
        return found.path

    def seen_key(self, found):
        return None


class S3Folder:
    def __init__(self, record, client):
        self.bucket, self.prefix, self.client = record.path, record.prefix or "", client

    def list(self):
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=self.prefix):
            for item in page.get("Contents", []):
                key = item["Key"]
                if Path(key).suffix.lower() in VIDEO_SUFFIXES:
                    modified = item["LastModified"]
                    stamp = (
                        modified.timestamp() if hasattr(modified, "timestamp") else float(modified)
                    )
                    yield FoundFile(
                        Path(key).name,
                        item["Size"],
                        stamp,
                        key=key,
                        etag=item.get("ETag", "").strip('"'),
                    )

    def fetch(self, found, workdir):
        target = Path(workdir) / Path(found.key).name
        self.client.download_file(self.bucket, found.key, str(target))
        return target

    def seen_key(self, found):
        return f"s3://{self.bucket}/{found.key}#{found.etag}"


def watch_root(settings) -> Path:
    return Path(settings.watch_folder_root).expanduser().resolve()


def resolve_local(path: str, settings) -> Path:
    """The folder, if it is a directory under WATCH_FOLDER_ROOT and outside MEDIA_DIR."""
    root = watch_root(settings)
    candidate = (root / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()
    media = settings.media_dir.resolve()
    if not candidate.is_relative_to(root) or candidate.is_relative_to(media):
        raise ApiError(
            "FOLDER_NOT_ALLOWED", f"Watched folders must be inside {root} (WATCH_FOLDER_ROOT).", 422
        )
    if not candidate.is_dir():
        raise ApiError("FOLDER_NOT_FOUND", f"{candidate} is not a folder.", 422)
    return candidate


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class Intake:
    def __init__(self, database, settings, clock=time.time, s3_factory=None, probe=probe_source):
        self.database, self.settings, self.clock = database, settings, clock
        self.s3_factory, self.probe = s3_factory or default_s3_client, probe

    def now(self):
        return int(self.clock() * 1000)

    def folder_source(self, record):
        if record.kind == "s3":
            return S3Folder(record, self.s3_factory(record))
        return LocalFolder(record, self.settings)

    def scan(self) -> dict:
        """Scan every watched folder once; returns counts of what happened."""
        stats = {"imported": 0, "duplicates": 0, "rejected": 0, "skipped": 0, "started": 0}
        with self.database.transaction() as db:
            folders = [(f.id, f.user_id) for f in db.scalars(select(WatchFolderRecord))]
        for folder_id, _user in folders:
            try:
                self.scan_folder(folder_id, stats)
                error = None
            except ApiError as exc:
                error = exc.message
            except Exception as exc:  # one broken folder must not stop the others
                logger.exception("Scanning watch folder %s failed", folder_id)
                error = f"Scan failed: {type(exc).__name__}"
            with self.database.transaction() as db:
                record = db.get(WatchFolderRecord, folder_id)
                if record:
                    record.last_scan_at, record.last_error = self.now(), error
        stats["started"] = self.start_waiting()
        return stats

    def scan_folder(self, folder_id, stats):
        with self.database.transaction() as db:
            record = db.get(WatchFolderRecord, folder_id)
            source = self.folder_source(record)
            user_id, campaign_id = record.user_id, record.campaign_id
            seen = set(
                db.scalars(
                    select(SourceFileRecord.remote_key).where(
                        SourceFileRecord.user_id == user_id,
                        SourceFileRecord.remote_key.is_not(None),
                    )
                )
            )
        for found in source.list():
            key = source.seen_key(found)
            if key in seen or found.size == 0 or self.clock() - found.modified < SETTLE_SECONDS:
                stats["skipped"] += 1
                continue
            with tempfile.TemporaryDirectory(prefix="intake-") as workdir:
                path = source.fetch(found, workdir)
                outcome = self.import_file(user_id, campaign_id, folder_id, found, path, key)
            stats[outcome] += 1

    def import_file(self, user_id, campaign_id, folder_id, found, path, key) -> str:
        digest = sha256_of(path)
        with self.database.transaction() as db:
            existing = db.scalar(
                select(SourceFileRecord).where(
                    SourceFileRecord.user_id == user_id, SourceFileRecord.sha256 == digest
                )
            )
            if existing:
                if key and not existing.remote_key:
                    existing.remote_key = key
                return "duplicates"
        record = SourceFileRecord(
            id=oid("src"),
            user_id=user_id,
            campaign_id=campaign_id,
            folder_id=folder_id,
            name=found.name,
            remote_key=key,
            sha256=digest,
            size=found.size,
            created_at=self.now(),
        )
        try:
            info = self.probe(path, self.settings.ffmpeg_binary)
            project_id = self.create_project(user_id, campaign_id, found, path, info)
        except ApiError as exc:
            record.status, record.error = "rejected", exc.message
            with self.database.transaction() as db:
                db.add(record)
            logger.info("Rejected %s: %s", found.name, exc.message)
            return "rejected"
        record.status, record.project_id = "waiting", project_id
        with self.database.transaction() as db:
            db.add(record)
        return "imported"

    def create_project(self, user_id, campaign_id, found, path, info) -> str:
        suffix = path.suffix.lower()
        with self.database.transaction() as db:
            store = Store(db, self.settings, self.clock)
            user = db.get(UserRecord, user_id)
            campaign = db.get(CampaignRecord, campaign_id)
            if not user or not user.active or not campaign:
                raise ApiError("NOT_FOUND", "The campaign or account no longer exists.", 404)
            store.quota(user, info["duration"])
            request = UploadRequest(
                fileName=found.name,
                title=Path(found.name).stem[:200],
                mimeType=VIDEO_SUFFIXES.get(suffix) or mimetypes.guess_type(found.name)[0],
                sizeBytes=found.size,
                durationSec=info["duration"],
                width=info["width"],
                height=info["height"],
                fps=info["fps"] or 30,
                hasVideo=True,
                hasAudio=True,
            )
            project = store.new_project(user, request)
            project_id = project.id
        root = self.settings.media_dir / "sources"
        root.mkdir(parents=True, exist_ok=True)
        stored = f"{project_id}{suffix}"
        temporary = root / (stored + ".part")
        shutil.copyfile(path, temporary)
        temporary.replace(root / stored)
        with self.database.transaction() as db:
            store = Store(db, self.settings, self.clock)
            project = db.get(ProjectRecord, project_id)
            store.add_upload(
                {
                    "uploadId": oid("upl"),
                    "projectId": project_id,
                    "userId": user_id,
                    "uploadUrl": f"watch://{found.name}",
                    "expiresAt": self.now(),
                    "storedName": stored,
                    "contentType": VIDEO_SUFFIXES.get(suffix, "video/mp4"),
                }
            )
            project.sourceReady = True
            db.add(
                CampaignSourceRecord(
                    project_id=project_id,
                    campaign_id=campaign_id,
                    user_id=user_id,
                    added_at=self.now(),
                )
            )
        return project_id

    def start_waiting(self) -> int:
        """Queue transcription + mining for waiting sources, one job per creator at a time."""
        started = 0
        with self.database.transaction() as db:
            waiting = [
                (r.id, r.user_id, r.project_id)
                for r in db.scalars(
                    select(SourceFileRecord)
                    .where(SourceFileRecord.status == "waiting")
                    .order_by(SourceFileRecord.created_at)
                )
            ]
        for record_id, user_id, project_id in waiting:
            with self.database.transaction() as db:
                store = Store(db, self.settings, self.clock)
                record = db.get(SourceFileRecord, record_id)
                if store.active_job(user_id):
                    continue
                if budget_open(db, self.settings, user_id, int(self.clock() * 1000), "ai"):
                    continue  # today's AI budget is used up: it waits for tomorrow
                project = db.get(ProjectRecord, project_id)
                user = db.get(UserRecord, user_id)
                if not project or project.status == "deleted" or not user:
                    record.status, record.error = "rejected", "The project was deleted."
                    continue
                try:
                    store.start(user, project, "process", Guidance(goal="viral"), None)
                except ApiError as exc:
                    if exc.code == "ACTIVE_JOB_EXISTS":
                        continue
                    record.status, record.error = "rejected", exc.message
                    continue
                record.status = "imported"
                started += 1
        return started


def default_s3_client(record):
    try:
        import boto3
    except ImportError as exc:
        raise ApiError(
            "S3_UNAVAILABLE", "Install boto3 to watch S3/Spaces folders (uv sync --extra kms).", 503
        ) from exc
    return boto3.client(
        "s3", endpoint_url=record.endpoint_url or None, region_name=record.region or None
    )
