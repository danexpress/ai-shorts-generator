"""Production-safe defaults: demo data, password login, and the media signing key."""

import os
import stat
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app.config import DEV_KEY_FILE, ConfigError, Settings
from app.database import Database
from app.main import create_app
from app.routers.media import media_signature
from app.startup import check_startup

KEY = "k" * 48


def clean_env(monkeypatch):
    for name in ("SEED_DEMO_DATA", "ALLOW_PASSWORD_LOGIN", "MEDIA_SIGNING_KEY", "APP_ENV"):
        monkeypatch.delenv(name, raising=False)


def test_demo_data_and_password_login_are_off_by_default(monkeypatch, tmp_path):
    clean_env(monkeypatch)
    settings = Settings(media_dir=tmp_path)
    assert settings.app_env == "development"
    assert settings.seed_demo_data is False
    assert settings.allow_password_login is False


def test_production_requires_a_real_signing_key_and_no_demo_seeding(monkeypatch, tmp_path):
    clean_env(monkeypatch)
    with pytest.raises(ConfigError, match="MEDIA_SIGNING_KEY"):
        Settings(app_env="production", media_dir=tmp_path)
    with pytest.raises(ConfigError, match="MEDIA_SIGNING_KEY"):
        Settings(app_env="production", media_dir=tmp_path, media_signing_key="short")
    with pytest.raises(ConfigError, match="SEED_DEMO_DATA"):
        Settings(app_env="production", media_signing_key=KEY, seed_demo_data=True)
    with pytest.raises(ConfigError, match="APP_ENV"):
        Settings(app_env="staging", media_signing_key=KEY)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("MEDIA_SIGNING_KEY", KEY)
    production = Settings(media_dir=tmp_path)
    assert production.media_signing_key == KEY
    assert not (tmp_path / DEV_KEY_FILE).exists()  # production never generates a key


def test_development_shares_one_random_key_and_tests_get_their_own(monkeypatch, tmp_path):
    clean_env(monkeypatch)
    first = Settings(app_env="development", media_dir=tmp_path)
    second = Settings(app_env="development", media_dir=tmp_path)  # e.g. the worker process
    assert first.media_signing_key == second.media_signing_key
    assert len(first.media_signing_key) >= 32
    assert first.media_signing_key != "local-development-media-key"
    path = tmp_path / DEV_KEY_FILE
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    other = tmp_path / "other"
    assert Settings(app_env="development", media_dir=other).media_signing_key != (
        first.media_signing_key
    )
    a, b = Settings(app_env="test"), Settings(app_env="test")
    assert a.media_signing_key != b.media_signing_key


def test_signing_never_uses_an_empty_key():
    with pytest.raises(RuntimeError):
        media_signature("prj_1", 1, "")


def test_production_refuses_to_start_with_demo_users(monkeypatch, tmp_path, clock):
    clean_env(monkeypatch)
    url = f"sqlite+pysqlite:///{tmp_path / 'prod.db'}"
    # A development database with the demo accounts, later pointed at by production.
    dev = Settings(app_env="test", database_url=url, media_dir=tmp_path, seed_demo_data=True)
    with TestClient(create_app(settings=dev, clock=clock)):
        pass
    production = replace(dev, app_env="production", seed_demo_data=False, media_signing_key=KEY)
    database = Database(url)
    try:
        with pytest.raises(ConfigError, match="maya@example.com"):
            check_startup(database, production)
    finally:
        database.dispose()
    with (
        pytest.raises(ConfigError, match="demo accounts"),
        TestClient(create_app(settings=production, clock=clock)),
    ):
        pass


def test_production_starts_on_a_clean_database_without_demo_users(monkeypatch, tmp_path, clock):
    clean_env(monkeypatch)
    settings = Settings(
        app_env="production",
        database_url=f"sqlite+pysqlite:///{tmp_path / 'clean.db'}",
        media_dir=tmp_path,
        media_signing_key=KEY,
    )
    with TestClient(create_app(settings=settings, clock=clock)) as client:
        assert client.get("/v1/auth/options").json()["password"] is False
        response = client.post(
            "/v1/auth/google", json={"email": "maya@example.com", "password": "DemoPass123!"}
        )
        assert response.status_code == 403  # password login is off, and nobody was seeded


# ---------- password-login throttling ----------


def attempt(client, email="maya@example.com", password="wrong"):
    return client.post("/v1/auth/google", json={"email": email, "password": password})


def test_five_failures_lock_the_account_for_fifteen_minutes(client, clock):
    for _ in range(5):
        assert attempt(client).status_code == 401
    locked = attempt(client, password="DemoPass123!")  # even the right password
    assert locked.status_code == 429
    assert locked.json()["error"]["code"] == "LOGIN_LOCKED"
    assert 1 <= int(locked.headers["Retry-After"]) <= 900
    assert attempt(client, "jon@example.com", "DemoPass123!").status_code == 200  # others fine
    clock.advance(15 * 60 + 1)
    assert attempt(client, password="DemoPass123!").status_code == 200


def test_success_clears_account_failures_and_old_failures_expire(client, clock):
    for _ in range(4):
        attempt(client)
    assert attempt(client, password="DemoPass123!").status_code == 200
    for _ in range(4):
        assert attempt(client).status_code == 401
    clock.advance(15 * 60 + 1)  # the window passed: the count starts again
    for _ in range(4):
        assert attempt(client).status_code == 401
    assert attempt(client, password="DemoPass123!").status_code == 200


def test_unknown_emails_lock_the_same_way(client):
    for _ in range(5):
        assert attempt(client, "nobody@example.com").status_code == 401
    assert attempt(client, "nobody@example.com").status_code == 429


def test_twenty_failures_lock_the_ip_address(client):
    for index in range(20):
        assert attempt(client, f"guess{index}@example.com").status_code == 401
    response = attempt(client, "jon@example.com", "DemoPass123!")
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "LOGIN_LOCKED"
