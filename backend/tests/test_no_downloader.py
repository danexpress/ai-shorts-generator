"""Sources are uploaded files only: no YouTube/URL downloader is installed or imported."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_yt_dlp_is_not_installed():
    assert importlib.util.find_spec("yt_dlp") is None


def test_no_code_imports_or_mentions_a_downloader():
    pyproject = (ROOT / "pyproject.toml").read_text()
    assert "yt-dlp" not in pyproject and "yt_dlp" not in pyproject
    offenders = [
        str(path.relative_to(ROOT))
        for folder in ("app", "clipper", "scripts")
        for path in (ROOT / folder).rglob("*.py")
        if "yt_dlp" in path.read_text() or "yt-dlp" in path.read_text()
    ]
    assert offenders == []


def test_url_import_endpoint_is_gone(client, headers):
    response = client.post(
        "/v1/projects/youtube",
        headers=headers,
        json={"url": "https://youtu.be/abcdefghijk", "rightsConfirmed": True},
    )
    assert response.status_code in (404, 405)
    assert client.get("/v1/me", headers=headers).json()["features"] == {}
