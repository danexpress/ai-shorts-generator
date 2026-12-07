"""Clip Factory phase 1: intake, transcription once, mining, variants and the render pool."""

import os
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest
from conftest import assert_error, rows
from test_highlights import FakeLLM
from test_transcription import FakeTranscriber

from app.campaigns.db_models import CampaignSourceRecord, ClipFingerprintRecord
from app.campaigns.fingerprint import ranges_overlap
from app.db_models import JobRecord, ProjectRecord, RenderRecord
from app.factory.backends import HFJobsBackend, RenderResult, RenderTask
from app.factory.db_models import CostRecord, SourceFileRecord, VariantRecord
from app.factory.mining import length_fit, mine, weighted
from app.factory.render import RenderPool
from app.factory.variants import plan_variants
from app.jobs.worker import ProcessingWorker
from app.llm import Usage
from app.renderer import RenderFailed, ffmpeg_path

CAMPAIGN = {"name": "Acme", "min_seconds": 10, "max_seconds": 20, "status": "active"}


@pytest.fixture
def settings(settings, tmp_path):
    (tmp_path / "watch").mkdir()
    return replace(
        settings,
        watch_folder_root=str(tmp_path / "watch"),
        mining_candidates=15,
        mining_escalate_top=2,
        factory_render_top=2,
        factory_variants=3,
        render_concurrency=2,
    )


def speech(seconds=36, sentence=4.0):
    """A transcript of numbered sentences, words every 0.5 s."""
    segments, t, n = [], 0.0, 1
    while t + sentence <= seconds:
        words = [
            {"w": w, "s": t + i * 0.5, "e": t + i * 0.5 + 0.4}
            for i, w in enumerate(f"Point {n} is a sharp claim.".split())
        ]
        segments.append(
            {
                "id": f"s{n}",
                "start": t,
                "end": t + sentence,
                "text": " ".join(w["w"] for w in words),
                "timing": "word",
                "words": words,
            }
        )
        t, n = t + sentence, n + 1
    return segments


def transcriber_result(seconds=36):
    return {
        "language": "en",
        "segments": [
            {
                "start": s["start"],
                "end": s["end"],
                "text": s["text"],
                "words": [
                    {"text": w["w"], "start": w["s"], "end": w["e"], "probability": 0.99}
                    for w in s["words"]
                ],
            }
            for s in speech(seconds)
        ],
    }


def cheap_answer(spans, base=6):
    return {
        "candidates": [
            {
                "start": a,
                "end": b,
                "hook": base + i % 3,
                "clarity": 7,
                "campaign_fit": 6,
                "hooks": [f"Hook {i} A", f"Hook {i} B", f"Hook {i} C"],
                "reason": f"Candidate {i}.",
            }
            for i, (a, b) in enumerate(spans)
        ]
    }


# ---------- scoring, mining and variants (no I/O) ----------


def test_length_fit_and_weights():
    assert (
        length_fit(15, 10, 20) == 10 and length_fit(10, 10, 20) == 5 and length_fit(21, 10, 20) == 0
    )
    assert weighted({"hook": 10, "clarity": 10, "campaign_fit": 10, "length_fit": 10}) == 10
    assert weighted({"hook": 10, "clarity": 0, "campaign_fit": 0, "length_fit": 0}) == 3.5


def test_mining_uses_the_cheap_model_and_escalates_only_the_top(settings):
    spans = [(0, 12), (24, 36), (48, 60), (72, 84), (96, 108), (120, 132)]
    cheap = FakeLLM(cheap_answer(spans))
    strong = FakeLLM(
        {
            "candidates": [
                {
                    "id": "c1",
                    "hook": 10,
                    "clarity": 10,
                    "campaign_fit": 10,
                    "hooks": ["Stronger hook"],
                    "reason": "Best.",
                },
                {
                    "id": "c2",
                    "hook": 2,
                    "clarity": 2,
                    "campaign_fit": 2,
                    "hooks": ["Weaker"],
                    "reason": "Overrated.",
                },
            ]
        }
    )
    found = mine(speech(140), 140, CAMPAIGN, settings, cheap, strong)
    assert len(found) == 6 and len(cheap.calls) == 1 and len(strong.calls) == 1
    assert strong.calls[0]["cached"].count("<candidate id=") == 2  # only the top 2 escalate
    assert [m["tier"] for m in found].count("escalated") == 2
    assert all(10 <= m["end"] - m["start"] <= 20 for m in found)
    assert found[0]["hook"] == "Stronger hook" and found[0]["score"] > found[1]["score"]
    assert found[-1]["reason"] == "Overrated."  # rescored down to last
    for m in found:
        assert set(m["scores"]) == {"hook", "clarity", "campaign_fit", "length_fit"}
        assert m["score"] == weighted(m["scores"])
    assert "Acme" in cheap.calls[0]["system"]


def test_variants_differ_but_stay_one_clip_for_fingerprinting():
    segments = speech(40)
    moment = SimpleNamespace(start=8.0, end=24.0, hook="A", hooks=["A", "B", "C"], project_id="prj")
    variants = plan_variants(moment, segments, 10, 20, 3)
    assert len(variants) == 3
    assert len({(v["hook_text"], v["caption_preset"]) for v in variants}) == 3
    assert len({(v["start"], v["end"]) for v in variants}) == 3  # length and opening differ
    assert all(10 <= v["end"] - v["start"] <= 20 for v in variants)
    clips = [
        SimpleNamespace(project_id="prj", source_start=v["start"], source_end=v["end"], hashes=[])
        for v in variants
    ]
    assert all(ranges_overlap(a, b) for a in clips for b in clips)  # one group: one gets posted


# ---------- intake ----------


@pytest.fixture(scope="module")
def clip_files(tmp_path_factory):
    folder = tmp_path_factory.mktemp("factory-clips")

    def make(name, seconds, pattern="testsrc2"):
        path = folder / name
        subprocess.run(
            [
                ffmpeg_path(),
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"{pattern}=size=320x568:rate=10:duration={seconds}",
                "-f",
                "lavfi",
                "-i",
                f"sine=duration={seconds}",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-shortest",
                str(path),
            ],
            check=True,
            capture_output=True,
            timeout=120,
        )
        return path

    return {"a": make("a.mp4", 36), "b": make("b.mp4", 33, "smptebars")}


def campaign(client, headers, **changes):
    response = client.post("/v1/campaigns", headers=headers, json={**CAMPAIGN, **changes})
    assert response.status_code == 200, response.text
    return response.json()


def drop(folder, source, name):
    target = folder / name
    target.write_bytes(source.read_bytes())
    os.utime(target, (1, 1))  # long settled
    return target


def test_watched_folder_imports_each_file_once(
    client, headers, settings, database, clip_files, tmp_path
):
    acme = campaign(client, headers)
    folder = tmp_path / "watch" / "acme"
    folder.mkdir()
    added = client.post(
        "/v1/factory/folders",
        headers=headers,
        json={"campaignId": acme["id"], "kind": "local", "path": "acme"},
    )
    assert added.status_code == 200, added.text
    drop(folder, clip_files["a"], "episode-1.mp4")
    (folder / "notes.mp4").write_text("not a video\n" * 100)
    os.utime(folder / "notes.mp4", (1, 1))
    view = client.post("/v1/factory/scan", headers=headers).json()
    by_name = {s["name"]: s for s in view["sources"]}
    assert by_name["episode-1.mp4"]["status"] == "imported"
    assert (
        by_name["notes.mp4"]["status"] == "rejected" and "readable" in by_name["notes.mp4"]["error"]
    )
    project = by_name["episode-1.mp4"]["project_id"]
    assert [r["project_id"] for r in rows(database, CampaignSourceRecord)] == [project]
    assert any(j["projectId"] == project for j in rows(database, JobRecord))
    assert 35 <= rows(database, ProjectRecord)[-1]["durationSec"] <= 37

    drop(folder, clip_files["a"], "episode-1-copy.mp4")  # same content, new name
    drop(folder, clip_files["b"], "episode-2.mp4")
    view = client.post("/v1/factory/scan", headers=headers).json()
    names = [s["name"] for s in view["sources"]]
    assert "episode-1-copy.mp4" not in names  # never imported (or transcribed) twice
    second = next(s for s in view["sources"] if s["name"] == "episode-2.mp4")
    assert second["status"] == "waiting"  # one processing job at a time per creator


def test_folders_must_stay_inside_the_watch_root(client, headers, settings, tmp_path):
    acme = campaign(client, headers)
    for path in ["/etc", "../outside", str(settings.media_dir)]:
        response = client.post(
            "/v1/factory/folders",
            headers=headers,
            json={"campaignId": acme["id"], "kind": "local", "path": path},
        )
        assert_error(response, 422, "FOLDER_NOT_ALLOWED")
    other = client.post(
        "/v1/factory/folders",
        headers=headers,
        json={"campaignId": "cmp_missing", "kind": "local", "path": "x"},
    )
    assert_error(other, 404, "NOT_FOUND")


class FakeS3:
    def __init__(self, files):
        self.files, self.downloads = files, 0

    def get_paginator(self, name):
        files = self.files

        class Pages:
            def paginate(self, Bucket, Prefix):
                return [
                    {
                        "Contents": [
                            {
                                "Key": k,
                                "Size": p.stat().st_size,
                                "LastModified": 1.0,
                                "ETag": '"e1"',
                            }
                            for k, p in files.items()
                            if k.startswith(Prefix)
                        ]
                    }
                ]

        return Pages()

    def download_file(self, bucket, key, target):
        self.downloads += 1
        with open(target, "wb") as out:
            out.write(self.files[key].read_bytes())


def test_s3_folders_download_new_objects_once(client, headers, app, database, clip_files):
    acme = campaign(client, headers)
    fake = FakeS3({"clips/ep1.mp4": clip_files["a"], "clips/readme.txt": clip_files["a"]})
    app.state.factory.intake.s3_factory = lambda record: fake
    added = client.post(
        "/v1/factory/folders",
        headers=headers,
        json={
            "campaignId": acme["id"],
            "kind": "s3",
            "path": "my-bucket",
            "prefix": "clips/",
            "endpointUrl": "https://ams3.digitaloceanspaces.com",
        },
    )
    assert added.status_code == 200, added.text
    client.post("/v1/factory/scan", headers=headers)
    client.post("/v1/factory/scan", headers=headers)
    assert fake.downloads == 1  # the ETag was seen: not downloaded again
    (source,) = rows(database, SourceFileRecord)
    assert (
        source["status"] == "imported" and source["remote_key"] == "s3://my-bucket/clips/ep1.mp4#e1"
    )


# ---------- transcription once, mining, approval, rendering ----------


@pytest.fixture
def factory_source(client, headers, settings, database, clock, clip_files, tmp_path, app):
    """An imported 36 s source, transcribed and mined by a local-mode worker."""
    acme = campaign(client, headers)
    folder = tmp_path / "watch" / "acme"
    folder.mkdir()
    client.post(
        "/v1/factory/folders",
        headers=headers,
        json={"campaignId": acme["id"], "kind": "local", "path": "acme"},
    )
    drop(folder, clip_files["a"], "ep.mp4")
    view = client.post("/v1/factory/scan", headers=headers).json()
    project = view["sources"][0]["project_id"]
    local = replace(settings, processing_mode="local", highlight_model="claude-opus-5-5")
    cheap = FakeLLM(cheap_answer([(0, 12), (12, 24), (24, 36)]))
    cheap.usage = Usage(calls=1, input_tokens=4000, output_tokens=900, cost=0.0009)
    cheap.usage.models.add("claude-haiku-5-5")
    strong = FakeLLM(
        {
            "candidates": [
                {
                    "id": "c1",
                    "hook": 9,
                    "clarity": 9,
                    "campaign_fit": 9,
                    "hooks": ["Best A", "Best B", "Best C"],
                    "reason": "Great.",
                },
                {
                    "id": "c2",
                    "hook": 8,
                    "clarity": 8,
                    "campaign_fit": 8,
                    "hooks": ["Next A"],
                    "reason": "Good.",
                },
            ]
        }
    )
    strong.usage = Usage(calls=1, input_tokens=900, output_tokens=300, cost=0.0096)
    worker = ProcessingWorker(
        database,
        local,
        FakeTranscriber(transcriber_result(36)),
        clock,
        mining_models=lambda: (cheap, strong),
    )
    worker.heartbeat_seconds = 0
    assert worker.run_once()  # transcribe
    assert worker.run_once()  # mine
    return SimpleNamespace(
        campaign=acme, project=project, cheap=cheap, strong=strong, worker=worker
    )


def test_mined_moments_are_stored_ranked_with_reasons_and_top_ones_queued(
    client, headers, database, factory_source
):
    moments = client.get(
        f"/v1/factory/projects/{factory_source.project}/moments", headers=headers
    ).json()
    assert len(moments) == 3 and [m["rank"] for m in moments] == [1, 2, 3]
    assert moments[0]["hook"] == "Best A" and moments[0]["tier"] == "escalated"
    assert moments[0]["reason"] == "Great." and moments[0]["scores"]["length_fit"] > 0
    assert [m["status"] for m in moments] == ["approved", "approved", "candidate"]
    assert len(moments[0]["variants"]) == 3 and moments[2]["variants"] == []
    project = next(p for p in rows(database, ProjectRecord) if p["id"] == factory_source.project)
    assert project["status"] == "ready" and project["suggestionCount"] == 3
    costs = {(c["stage"], c["kind"]): c["amount_usd"] for c in rows(database, CostRecord)}
    assert costs[("mining", "ai")] in (0.0009, 0.0096)
    approved = client.post(
        f"/v1/factory/moments/{moments[2]['id']}/approve", headers=headers
    ).json()
    assert approved[2]["status"] == "approved" and len(approved[2]["variants"]) == 3


def test_a_source_is_transcribed_only_once(database, settings, clock, factory_source):
    transcriber = factory_source.worker._transcriber
    assert transcriber.calls == 1


class FakeBackend:
    name = "fake"

    def __init__(self, fail_first=0):
        self.calls, self.fail_first = [], fail_first

    def render(self, task: RenderTask):
        self.calls.append(task)
        if self.fail_first:
            self.fail_first -= 1
            raise RenderFailed("GPU hiccup")
        task.destination.write_bytes(b"rendered video")
        return RenderResult(1.5, 0.004, "gpu")


def test_render_pool_renders_variants_with_hooks_records_cost_and_fingerprints(
    database, settings, clock, factory_source
):
    backend = FakeBackend(fail_first=1)
    pool = RenderPool(database, settings, clock, backend)
    assert pool.run() == 7  # 6 variants + one retry after a failure
    variants = rows(database, VariantRecord)
    assert {v["status"] for v in variants} == {"rendered"}
    assert all(v["backend"] == "fake" and v["cost_usd"] == 0.004 for v in variants)
    renders = {r["id"] for r in rows(database, RenderRecord)}
    assert {v["render_id"] for v in variants} <= renders
    fingerprints = {f["render_id"] for f in rows(database, ClipFingerprintRecord)}
    assert {v["render_id"] for v in variants} <= fingerprints
    hooks = {v["hook_text"] for v in variants}
    assert all(any(f"Hook,,0,0,0,,{h}" in t.captions_ass for h in hooks) for t in backend.calls)
    gpu = [c for c in rows(database, CostRecord) if c["stage"] == "render"]
    assert round(sum(c["amount_usd"] for c in gpu), 4) == round(6 * 0.004, 4)


def test_variants_that_break_the_brief_are_not_rendered(
    client, headers, database, settings, clock, factory_source
):
    client.put(
        f"/v1/campaigns/{factory_source.campaign['id']}",
        headers=headers,
        json={**CAMPAIGN, "max_seconds": 5, "min_seconds": 1},
    )
    backend = FakeBackend()
    RenderPool(database, settings, clock, backend).run()
    assert backend.calls == []
    variants = rows(database, VariantRecord)
    assert {v["status"] for v in variants} == {"failed"}
    assert "Shorten it" in variants[0]["error"]


def test_a_real_local_render_of_a_variant(database, settings, clock, factory_source):
    from app.factory.backends import LocalBackend

    pool = RenderPool(database, settings, clock, LocalBackend(settings))
    assert pool.run(limit=1) == 1
    (done,) = [v for v in rows(database, VariantRecord) if v["status"] == "rendered"]
    render = next(r for r in rows(database, RenderRecord) if r["id"] == done["render_id"])
    assert (settings.media_dir / "renders" / render["storedName"]).stat().st_size > 1000
    (fp,) = [
        f for f in rows(database, ClipFingerprintRecord) if f["render_id"] == done["render_id"]
    ]
    assert len(fp["hashes"]) >= 10


# ---------- Hugging Face Jobs backend (stand-in client) ----------


class FakeHub:
    def __init__(self, stage="COMPLETED"):
        self.stage, self.calls = stage, []

    def sync_job_volume(self, local, mount, read_only=True):
        self.calls.append(("volume", mount, read_only))
        return SimpleNamespace(
            source=f"user/jobs-artifacts{mount}", path=None, local=local, mount=mount
        )

    def run_job(self, **kwargs):
        self.calls.append(("run", kwargs))
        self.out = next(v for v in kwargs["volumes"] if v.mount == "/out")
        return SimpleNamespace(id="job-1")

    def wait_for_job(self, job_id, timeout=None):
        return SimpleNamespace(status=SimpleNamespace(stage=self.stage, message="boom"))

    def sync_bucket(self, remote, local):
        self.calls.append(("sync", remote, local))
        with open(os.path.join(local, "clip.mp4"), "wb") as out:
            out.write(b"remote render")


def test_hf_jobs_backend_runs_the_same_ffmpeg_command_remotely(settings, clip_files, tmp_path):
    hub = FakeHub()
    backend = HFJobsBackend(
        replace(settings, hf_job_flavor="cpu-upgrade", hf_job_price_per_hour=0.03), hub=hub
    )
    destination = tmp_path / "out.mp4"
    result = backend.render(
        RenderTask(clip_files["a"], destination, 5.0, 10.0, captions_ass="[Script Info]\n")
    )
    assert destination.read_bytes() == b"remote render"
    run = next(c[1] for c in hub.calls if c[0] == "run")
    assert run["flavor"] == "cpu-upgrade" and run["image"] == settings.hf_job_image
    assert run["command"][0] != "ffmpeg" and "/in/segment.mp4" in run["command"]
    assert "/out/clip.mp4" == run["command"][-1] and any(
        "ass=/in/captions.ass" in a for a in run["command"]
    )
    assert ("volume", "/in", True) in hub.calls and ("volume", "/out", False) in hub.calls
    assert result.cost_usd == 0.0005 and result.kind == "cpu"  # one started minute at $0.03/h


def test_hf_jobs_failures_raise(settings, clip_files, tmp_path):
    backend = HFJobsBackend(settings, hub=FakeHub(stage="ERROR"))
    with pytest.raises(RenderFailed, match="ended boom"):
        backend.render(RenderTask(clip_files["a"], tmp_path / "out.mp4", 1.0, 5.0))


def test_hf_jobs_backend_accepts_the_job_stage_enum(settings, clip_files, tmp_path):
    from enum import Enum

    class JobStage(str, Enum):  # same shape as huggingface_hub.JobStage
        COMPLETED = "COMPLETED"

    backend = HFJobsBackend(settings, hub=FakeHub(stage=JobStage.COMPLETED))
    backend.render(RenderTask(clip_files["a"], tmp_path / "out.mp4", 1.0, 5.0))
    assert (tmp_path / "out.mp4").read_bytes() == b"remote render"
