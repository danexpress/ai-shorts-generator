"""Uploads are measured on the server with real files: container, codecs and duration."""

import subprocess

import pytest
from conftest import SOURCE, assert_error, login, record

from app.db_models import ProjectRecord, UserRecord
from app.renderer import ffmpeg_path

pytestmark = pytest.mark.real_probe


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    folder = tmp_path_factory.mktemp("probe-clips")

    def make(name, seconds, codec="libx264", audio=True, container="mp4"):
        path = folder / f"{name}.{container}"
        command = [ffmpeg_path(), "-v", "error", "-y", "-f", "lavfi"]
        command += ["-i", f"testsrc=size=160x120:rate=5:duration={seconds}"]
        if audio:
            command += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
        command += ["-c:v", codec, "-pix_fmt", "yuv420p"]
        if codec == "libx264":
            command += ["-preset", "ultrafast"]
        if audio:
            command += ["-c:a", "aac" if container == "mp4" else "libopus"]
        command += ["-shortest", str(path)]
        subprocess.run(command, check=True, capture_output=True, timeout=120)
        return path

    fake = folder / "notes.mp4"
    fake.write_text("This is a text file renamed to .mp4, not a video.\n" * 50)
    return {
        "valid": make("valid", 45),
        "short": make("short", 10),
        "silent": make("silent", 40, audio=False),
        "long": make("long", 150),
        "webm": make("valid-webm", 35, codec="libvpx-vp9", container="webm"),
        "fake": fake,
    }


def upload(client, headers, path, mime="video/mp4", **declared):
    data = path.read_bytes()
    metadata = {**SOURCE, "fileName": path.name, "mimeType": mime, **declared}
    metadata["sizeBytes"] = len(data)
    created = client.post("/v1/uploads", headers=headers, json=metadata)
    assert created.status_code == 200, created.text
    response = client.post(
        f"/v1/uploads/{created.json()['uploadId']}/media",
        headers={**headers, "Content-Type": mime},
        content=data,
    )
    return created.json(), response


def test_valid_upload_records_the_measured_duration_not_the_declared_one(
    client, headers, database, settings, clips
):
    created, response = upload(client, headers, clips["valid"], durationSec=31)
    assert response.status_code == 200, response.text
    project = record(database, ProjectRecord, created["projectId"])
    assert 44 <= project["durationSec"] <= 46  # the real 45 seconds, not the declared 31
    assert (project["width"], project["height"]) == (160, 120)
    assert (settings.media_dir / "sources" / f"{created['projectId']}.mp4").exists()


def test_webm_with_vp9_is_accepted(client, headers, clips):
    _created, response = upload(client, headers, clips["webm"], mime="video/webm")
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "clip,status,code",
    [
        ("fake", 415, "UNSUPPORTED_MEDIA"),  # right extension and MIME, not a video
        ("short", 422, "SOURCE_TOO_SHORT"),  # declared 300 s, really 10 s
        ("silent", 422, "MEDIA_PROBE_FAILED"),  # no audio to transcribe
    ],
)
def test_invalid_files_are_rejected_and_deleted(
    client, headers, settings, clips, clip, status, code
):
    created, response = upload(client, headers, clips[clip])
    assert_error(response, status, code)
    assert not (settings.media_dir / "sources" / f"{created['projectId']}.mp4").exists()
    done = client.post(f"/v1/uploads/{created['uploadId']}/complete", headers=headers)
    assert done.status_code == 409  # nothing was stored, so the upload can't complete


def test_quota_uses_the_real_duration(client, database, clips):
    headers = login(client, "jon@example.com")
    used = client.get("/v1/usage", headers=headers).json()["usedMinutes"]
    with database.transaction() as session:
        user = session.query(UserRecord).filter_by(email="jon@example.com").one()
        user.limitMinutes, user.unlimitedUsage = used + 2, False  # 2 minutes left
    # Declared as 31 seconds (fits the 2 minutes left), really 150 seconds (doesn't).
    _created, response = upload(client, headers, clips["long"], durationSec=31)
    assert_error(response, 402, "MONTHLY_LIMIT_REACHED")
    _created, response = upload(client, headers, clips["valid"], durationSec=31)
    assert response.status_code == 200, response.text


def test_without_ffprobe_the_bundled_ffmpeg_measures_the_file(client, headers, monkeypatch, clips):
    import shutil

    real_which = shutil.which
    monkeypatch.setattr(
        "app.media_probe.shutil.which", lambda name: None if name == "ffprobe" else real_which(name)
    )
    _created, response = upload(client, headers, clips["valid"], durationSec=31)
    assert response.status_code == 200, response.text
    _created, response = upload(client, headers, clips["fake"])
    assert_error(response, 415, "UNSUPPORTED_MEDIA")
    _created, response = upload(client, headers, clips["short"])
    assert_error(response, 422, "SOURCE_TOO_SHORT")
