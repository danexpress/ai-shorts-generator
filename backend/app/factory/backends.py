"""Render backends: where a variant's FFmpeg render runs, and what it cost.

`LocalBackend` runs FFmpeg on this machine. `HFJobsBackend` sends the same FFmpeg command
to Hugging Face Jobs (pay-as-you-go, billed per minute) for overflow. Both build the
command with `renderer.render_args`, so output is identical wherever it runs.

The HF backend follows the huggingface_hub Jobs API (`sync_job_volume`, `run_job` with
volumes, `wait_for_job`, `sync_bucket`). It is covered by tests with a stand-in client
only; it has not been run against the live service.
"""

import math
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from ..renderer import RenderFailed, ffmpeg_path, render_args, render_short

SEGMENT_MARGIN = 2.0  # seconds kept before the clip when cutting the upload for HF


@dataclass
class RenderTask:
    source: Path
    destination: Path
    start: float
    duration: float
    resolution: int = 1080
    framing: str = "crop"
    captions_ass: str | None = None
    fonts_dir: Path | None = None


@dataclass
class RenderResult:
    seconds: float
    cost_usd: float
    kind: str  # cpu | gpu


class LocalBackend:
    name = "local"

    def __init__(self, settings):
        self.settings = settings

    def render(self, task: RenderTask) -> RenderResult:
        started = time.monotonic()
        render_short(
            task.source,
            task.destination,
            task.start,
            task.duration,
            task.resolution,
            self.settings.ffmpeg_binary,
            framing=task.framing,
            captions_ass=task.captions_ass,
            fonts_dir=task.fonts_dir,
        )
        return RenderResult(time.monotonic() - started, 0.0, "cpu")


class HFJobsBackend:
    name = "hf"
    COMPLETED = "COMPLETED"

    def __init__(self, settings, hub=None, timeout: int = 1800):
        if hub is None:
            try:
                import huggingface_hub as hub
            except ImportError as exc:  # optional dependency
                raise RenderFailed("Install huggingface_hub (uv sync --extra hf).") from exc
        self.settings, self.hub, self.timeout = settings, hub, timeout

    def cut_segment(self, task: RenderTask, folder: Path) -> tuple[Path, float]:
        """Upload only the stretch being rendered (stream copy, no re-encode)."""
        lead = min(SEGMENT_MARGIN, task.start)
        segment = folder / ("segment" + task.source.suffix)
        result = subprocess.run(
            [
                ffmpeg_path(self.settings.ffmpeg_binary),
                "-v", "error", "-y",
                "-ss", f"{task.start - lead:.3f}",
                "-i", str(task.source),
                "-t", f"{task.duration + lead + SEGMENT_MARGIN:.3f}",
                "-map", "0", "-c", "copy",
                str(segment),
            ],
            capture_output=True,
            timeout=600,
            check=False,
        )  # fmt: skip
        if result.returncode or not segment.is_file():
            raise RenderFailed("Could not cut the source segment for the remote render.")
        return segment, lead

    def render(self, task: RenderTask) -> RenderResult:
        started = time.monotonic()
        with (
            tempfile.TemporaryDirectory(prefix="hf-in-") as inputs,
            tempfile.TemporaryDirectory(prefix="hf-out-") as outputs,
        ):
            folder = Path(inputs)
            segment, lead = self.cut_segment(task, folder)
            ass_filter = None
            if task.captions_ass:
                (folder / "captions.ass").write_text(task.captions_ass, "utf-8")
                ass_filter = "ass=/in/captions.ass"
                if task.fonts_dir:
                    shutil.copytree(task.fonts_dir, folder / "fonts")
                    ass_filter += ":fontsdir=/in/fonts"
            source_volume = self.hub.sync_job_volume(str(folder), "/in")
            output_volume = self.hub.sync_job_volume(outputs, "/out", read_only=False)
            args = render_args(
                "ffmpeg",
                f"/in/{segment.name}",
                "/out/clip.mp4",
                lead,
                task.duration,
                task.resolution,
                task.framing,
                ass_filter,
            )
            # HF_JOB_IMAGE must have an FFmpeg build with libass as its entrypoint (the
            # default jrottenberg/ffmpeg image does), so the command is FFmpeg's arguments.
            # How Jobs combines `command` with an image entrypoint is not verified live.
            job = self.hub.run_job(
                image=self.settings.hf_job_image,
                command=args[1:],
                flavor=self.settings.hf_job_flavor,
                timeout=self.timeout,
                volumes=[source_volume, output_volume],
                labels={"app": "clip-factory"},
            )
            info = self.hub.wait_for_job(job.id, timeout=self.timeout + 300)
            stage = getattr(getattr(info, "status", None), "stage", None)
            stage = getattr(stage, "value", stage)  # a JobStage enum member, or its value
            elapsed = time.monotonic() - started
            cost = self.cost(elapsed)
            if stage != self.COMPLETED:
                message = getattr(info.status, "message", None) or stage
                raise RenderFailed(f"Hugging Face job {job.id} ended {message}.")
            path = getattr(output_volume, "path", None)
            remote = f"hf://buckets/{output_volume.source}" + (f"/{path}" if path else "")
            self.hub.sync_bucket(remote, outputs)
            produced = Path(outputs) / "clip.mp4"
            if not produced.is_file() or produced.stat().st_size == 0:
                raise RenderFailed(f"Hugging Face job {job.id} produced no video.")
            shutil.move(str(produced), task.destination)
        return RenderResult(
            elapsed, cost, "gpu" if "cpu" not in self.settings.hf_job_flavor else "cpu"
        )

    def cost(self, seconds: float) -> float:
        """Billed per started minute at the flavor's hourly price."""
        minutes = max(1, math.ceil(seconds / 60))
        return round(minutes * self.settings.hf_job_price_per_hour / 60, 6)


def build_backend(settings, name: str | None = None):
    name = (name or settings.render_backend).lower()
    if name == "hf":
        return HFJobsBackend(settings)
    return LocalBackend(settings)
