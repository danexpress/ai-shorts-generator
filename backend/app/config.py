import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

ENVIRONMENTS = ("development", "test", "production")
DEV_KEY_FILE = ".dev-media-signing-key"
MIN_SIGNING_KEY_LENGTH = 32


class ConfigError(RuntimeError):
    """The configuration is unsafe or invalid; the process must not start."""


def flag(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes"}


def development_key(media_dir: Path) -> str:
    """A random key shared by this machine's dev processes (API and workers).

    Created once with owner-only permissions in MEDIA_DIR; never used in production.
    """
    media_dir.mkdir(parents=True, exist_ok=True)
    path = media_dir / DEV_KEY_FILE
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        key = path.read_text().strip()
        if len(key) >= MIN_SIGNING_KEY_LENGTH:
            return key
        path.unlink(missing_ok=True)
        return development_key(media_dir)
    key = secrets.token_urlsafe(48)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(key)
    return key


@dataclass(frozen=True)
class Settings:
    # development (default) | test | production. Production refuses unsafe settings.
    app_env: str = field(
        default_factory=lambda: os.environ.get("APP_ENV", "development").strip().lower()
    )
    database_url: str = field(
        default_factory=lambda: os.environ.get(
            "DATABASE_URL",
            "sqlite+pysqlite:///" + str(Path(__file__).resolve().parents[1] / "ai_shorts.db"),
        )
    )
    media_dir: Path = field(
        default_factory=lambda: (
            Path(os.environ.get("MEDIA_DIR", str(Path(__file__).resolve().parents[1] / "media")))
            .expanduser()
            .resolve()
        )
    )
    # Required in production (32+ characters). Development and test generate a random one.
    media_signing_key: str = field(
        default_factory=lambda: os.environ.get("MEDIA_SIGNING_KEY", "").strip(), repr=False
    )
    ffmpeg_binary: str | None = field(default_factory=lambda: os.environ.get("FFMPEG_BIN"))
    # Demo users with a published password. Never allowed in production.
    seed_demo_data: bool = field(default_factory=lambda: flag("SEED_DEMO_DATA", "false"))
    # "local" runs real transcription in `make worker`; "demo" keeps the clock-driven
    # simulator (canned transcript, no worker needed).
    processing_mode: str = field(
        default_factory=lambda: os.environ.get("PROCESSING_MODE", "local").strip().lower()
    )
    whisper_model: str = field(default_factory=lambda: os.environ.get("WHISPER_MODEL", "small"))
    # auto: MLX on the Apple-silicon GPU when available, else faster-whisper (CUDA/CPU).
    whisper_backend: str = field(
        default_factory=lambda: os.environ.get("WHISPER_BACKEND", "auto").strip().lower()
    )
    whisper_device: str = field(default_factory=lambda: os.environ.get("WHISPER_DEVICE", "auto"))
    whisper_compute_type: str = field(
        default_factory=lambda: os.environ.get("WHISPER_COMPUTE_TYPE", "auto")
    )
    # Empty means auto-detect the spoken language.
    whisper_language: str = field(default_factory=lambda: os.environ.get("WHISPER_LANGUAGE", ""))
    # "whisperx" adds forced alignment (install with `uv sync --extra align`).
    whisper_align: str = field(
        default_factory=lambda: os.environ.get("WHISPER_ALIGN", "").strip().lower()
    )
    # Highlight detection (Claude API). "demo" keeps the built-in demo analyzer.
    highlight_model: str = field(
        default_factory=lambda: os.environ.get("HIGHLIGHT_MODEL", "claude-opus-5-5").strip()
    )
    highlight_effort: str = field(
        default_factory=lambda: os.environ.get("HIGHLIGHT_EFFORT", "high").strip().lower()
    )
    highlight_candidates: int = field(
        default_factory=lambda: int(os.environ.get("HIGHLIGHT_CANDIDATES", "3"))
    )
    highlight_min_seconds: float = 20
    highlight_max_seconds: float = 40
    # Transcripts estimated above this many tokens are split into overlapping windows.
    highlight_window_tokens: int = field(
        default_factory=lambda: int(os.environ.get("HIGHLIGHT_WINDOW_TOKENS", "100000"))
    )
    # "default" = server-side refusal fallback chosen by Anthropic; "off" disables it.
    highlight_fallbacks: str = field(
        default_factory=lambda: os.environ.get("HIGHLIGHT_FALLBACKS", "default").strip().lower()
    )
    # Re-rank candidates with audio loudness peaks and scene changes (FFmpeg).
    highlight_signals: bool = field(
        default_factory=lambda: (
            os.environ.get("HIGHLIGHT_SIGNALS", "false").lower() in {"1", "true", "yes"}
        )
    )
    # Story Mode script writing (Claude API). "demo" writes a canned script offline.
    story_model: str = field(
        default_factory=lambda: os.environ.get("STORY_MODEL", "claude-opus-5-5").strip()
    )
    story_effort: str = field(
        default_factory=lambda: os.environ.get("STORY_EFFORT", "medium").strip().lower()
    )
    story_fallbacks: str = field(
        default_factory=lambda: os.environ.get("STORY_FALLBACKS", "default").strip().lower()
    )
    # Clipper Mode: reads pasted campaign briefs into a draft (Claude, or openai:<model>).
    campaign_model: str = field(
        default_factory=lambda: os.environ.get("CAMPAIGN_MODEL", "claude-opus-5-5").strip()
    )
    # Clip Factory: a cheap model finds many candidates, a strong one rescores the best.
    mining_model: str = field(
        default_factory=lambda: os.environ.get("MINING_MODEL", "claude-haiku-5-5").strip()
    )
    mining_escalation_model: str = field(
        default_factory=lambda: os.environ.get("MINING_ESCALATION_MODEL", "claude-opus-5-5").strip()
    )
    mining_candidates: int = field(
        default_factory=lambda: min(30, max(15, int(os.environ.get("FACTORY_CANDIDATES", "20"))))
    )
    mining_escalate_top: int = field(
        default_factory=lambda: int(os.environ.get("FACTORY_ESCALATE_TOP", "5"))
    )
    # Local watched folders must be inside this directory (never inside MEDIA_DIR).
    watch_folder_root: str = field(
        default_factory=lambda: os.environ.get("WATCH_FOLDER_ROOT", "~/ClipFactory").strip()
    )
    # Moments per source approved for rendering automatically (more can be approved later).
    factory_render_top: int = field(
        default_factory=lambda: int(os.environ.get("FACTORY_RENDER_TOP", "6"))
    )
    factory_variants: int = field(
        default_factory=lambda: max(1, int(os.environ.get("FACTORY_VARIANTS", "3")))
    )
    # Daily spending caps per creator (UTC day): mining AI and render compute (HF Jobs
    # GPU/CPU). At the cap the breaker opens: no new mining or paid renders until tomorrow.
    factory_daily_ai_usd: float = field(
        default_factory=lambda: max(0.0, float(os.environ.get("FACTORY_DAILY_AI_USD", "5") or 0))
    )
    factory_daily_gpu_usd: float = field(
        default_factory=lambda: max(0.0, float(os.environ.get("FACTORY_DAILY_GPU_USD", "5") or 0))
    )
    # Error alerts (Sentry). Empty: alerts are only logged.
    sentry_dsn: str = field(default_factory=lambda: os.environ.get("SENTRY_DSN", "").strip())
    render_concurrency: int = field(
        default_factory=lambda: max(1, int(os.environ.get("RENDER_CONCURRENCY", "2")))
    )
    # local | hf (Hugging Face Jobs, pay-as-you-go; needs HF_TOKEN and huggingface_hub)
    render_backend: str = field(
        default_factory=lambda: os.environ.get("RENDER_BACKEND", "local").strip().lower()
    )
    hf_job_flavor: str = field(
        default_factory=lambda: os.environ.get("HF_JOB_FLAVOR", "cpu-upgrade").strip()
    )
    hf_job_image: str = field(
        default_factory=lambda: os.environ.get(
            "HF_JOB_IMAGE", "jrottenberg/ffmpeg:6.1-ubuntu"
        ).strip()
    )
    # Hugging Face's listed hourly price for the flavor, for cost tracking.
    hf_job_price_per_hour: float = field(
        default_factory=lambda: float(os.environ.get("HF_JOB_PRICE_PER_HOUR", "0.03"))
    )
    # Story Mode voiceover: kokoro (local, free) | elevenlabs (hosted) | demo (tones).
    story_tts_provider: str = field(
        default_factory=lambda: os.environ.get("STORY_TTS_PROVIDER", "kokoro").strip().lower()
    )
    elevenlabs_api_key: str = field(
        default_factory=lambda: os.environ.get("ELEVENLABS_API_KEY", "").strip()
    )
    elevenlabs_model: str = field(
        default_factory=lambda: os.environ.get("ELEVENLABS_MODEL", "eleven_multilingual_v2").strip()
    )
    # "voice_id:Label,voice_id:Label"; empty uses a few premade voices.
    elevenlabs_voices: str = field(default_factory=lambda: os.environ.get("ELEVENLABS_VOICES", ""))
    elevenlabs_cost_per_1k_chars: float = field(
        default_factory=lambda: float(os.environ.get("ELEVENLABS_COST_PER_1K_CHARS", "0") or 0)
    )
    # Story Mode background loops and music you add yourself (royalty-free or your own).
    # Empty: MEDIA_DIR/story-library/backgrounds and MEDIA_DIR/story-library/music.
    story_backgrounds_dir: str = field(
        default_factory=lambda: os.environ.get("STORY_BACKGROUNDS_DIR", "").strip()
    )
    story_music_dir: str = field(
        default_factory=lambda: os.environ.get("STORY_MUSIC_DIR", "").strip()
    )
    # Story Mode v2 AI scene images: flux (local, free) | openai (hosted) | demo.
    story_image_provider: str = field(
        default_factory=lambda: os.environ.get("STORY_IMAGE_PROVIDER", "flux").strip().lower()
    )
    flux_model: str = field(
        default_factory=lambda: os.environ.get(
            "FLUX_MODEL", "mflux-community/flux-1-schnell-mflux-q4"
        ).strip()
    )
    # 576x1024 draws about 3x faster than 768x1344 with little visible loss behind captions.
    flux_size: str = field(default_factory=lambda: os.environ.get("FLUX_SIZE", "576x1024").strip())
    openai_api_key: str = field(
        default_factory=lambda: os.environ.get("OPENAI_API_KEY", "").strip()
    )
    openai_image_model: str = field(
        default_factory=lambda: os.environ.get("OPENAI_IMAGE_MODEL", "gpt-image-2").strip()
    )
    openai_image_size: str = field(
        default_factory=lambda: os.environ.get("OPENAI_IMAGE_SIZE", "1024x1536").strip()
    )
    openai_image_quality: str = field(
        default_factory=lambda: os.environ.get("OPENAI_IMAGE_QUALITY", "medium").strip()
    )
    openai_cost_per_image: float = field(
        default_factory=lambda: float(os.environ.get("OPENAI_COST_PER_IMAGE", "0") or 0)
    )
    # Story cache entries (scripts, scene audio, generated loops) unused this long are pruned.
    story_cache_days: float = field(
        default_factory=lambda: float(os.environ.get("STORY_CACHE_DAYS", "30") or 30)
    )
    job_lease_seconds: int = 300
    # Sign-in. Google OIDC is enabled when both client values are set.
    google_client_id: str = field(default_factory=lambda: os.environ.get("GOOGLE_CLIENT_ID", ""))
    google_client_secret: str = field(
        default_factory=lambda: os.environ.get("GOOGLE_CLIENT_SECRET", ""), repr=False
    )
    # Email/password sign-in (demo accounts, local development). Disable in production.
    allow_password_login: bool = field(
        default_factory=lambda: flag("ALLOW_PASSWORD_LOGIN", "false")
    )
    # Private beta: Google accounts may create a user only when their verified email
    # is invited (an existing invited user, or listed here), unless signup is open.
    beta_invite_emails: frozenset = field(
        default_factory=lambda: frozenset(
            e.strip().lower()
            for e in os.environ.get("BETA_INVITE_EMAILS", "").split(",")
            if e.strip()
        )
    )
    open_signup: bool = field(
        default_factory=lambda: (
            os.environ.get("OPEN_SIGNUP", "false").lower() in {"1", "true", "yes"}
        )
    )
    backend_public_url: str = field(
        default_factory=lambda: os.environ.get(
            "BACKEND_PUBLIC_URL", "http://127.0.0.1:8000"
        ).rstrip("/")
    )
    frontend_public_url: str = field(
        default_factory=lambda: os.environ.get(
            "FRONTEND_PUBLIC_URL", "http://127.0.0.1:3000"
        ).rstrip("/")
    )
    session_access_seconds: int = 900
    session_refresh_seconds: int = 30 * 86_400
    login_state_seconds: int = 600
    token_ttl_seconds: int = 3600
    upload_ttl_seconds: int = 900
    transcription_seconds: float = 4
    analysis_seconds: float = 3
    source_retention_hours: int = 24
    analysis_retention_days: int = 30
    render_retention_days: int = 7
    history_retention_days: int = 90
    # Explicit allowlist: no wildcard origins with browser credentials.
    cors_origins: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            origin.strip()
            for origin in os.environ.get(
                "CORS_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000"
            ).split(",")
            if origin.strip()
        )
    )
    # AI actions (regenerated moments, Story scripts and previews) per user per month.
    ai_monthly_actions: int = field(
        default_factory=lambda: int(os.environ.get("AI_MONTHLY_ACTIONS", "100"))
    )
    # Smart Edit word timing: "whisperx" forced alignment (needs `uv sync --extra smartedit`),
    # or "" for Whisper's own word times (marked approximate).
    smartedit_align: str = field(
        default_factory=lambda: os.environ.get("SMARTEDIT_ALIGN", "whisperx").strip().lower()
    )
    # Label who is speaking (SpeechBrain speaker embeddings + clustering, no HF token).
    smartedit_diarize: bool = field(
        default_factory=lambda: (
            os.environ.get("SMARTEDIT_DIARIZE", "true").strip().lower()
            in {"1", "true", "yes", "on"}
        )
    )
    # Smart Edit drafting: a cheap model, escalated once when its EDL fails validation.
    smartedit_model: str = field(
        default_factory=lambda: os.environ.get("SMARTEDIT_MODEL", "claude-haiku-5-5").strip()
    )
    smartedit_escalation_model: str = field(
        default_factory=lambda: os.environ.get(
            "SMARTEDIT_ESCALATION_MODEL", "claude-sonnet-5-5"
        ).strip()
    )
    # Shared folder for downloaded vision models (face detector); empty: ~/.cache/…
    smartedit_models_dir: str = field(
        default_factory=lambda: os.environ.get("SMARTEDIT_MODELS_DIR", "").strip()
    )
    # Smart Edit B-roll: stock sources (free API keys), AI images and the relevance check.
    pexels_api_key: str = field(
        default_factory=lambda: os.environ.get("PEXELS_API_KEY", "").strip()
    )
    pixabay_api_key: str = field(
        default_factory=lambda: os.environ.get("PIXABAY_API_KEY", "").strip()
    )
    # flux (local) | hf (Hugging Face Inference, needs HF_TOKEN) | openai | none
    smartedit_image_provider: str = field(
        default_factory=lambda: os.environ.get("SMARTEDIT_IMAGE_PROVIDER", "flux").strip().lower()
    )
    hf_image_model: str = field(
        default_factory=lambda: os.environ.get(
            "HF_IMAGE_MODEL", "black-forest-labs/FLUX.1-schnell"
        ).strip()
    )
    smartedit_vision_model: str = field(
        default_factory=lambda: os.environ.get("SMARTEDIT_VISION_MODEL", "claude-haiku-5-5").strip()
    )
    smartedit_max_overlays: int = field(
        default_factory=lambda: max(0, min(8, int(os.environ.get("SMARTEDIT_MAX_OVERLAYS", "4"))))
    )
    # Relevance score (0-10) an asset needs to be used; below it, the next source is tried.
    smartedit_relevance_min: float = field(
        default_factory=lambda: float(os.environ.get("SMARTEDIT_RELEVANCE_MIN", "6"))
    )
    # Smart Edit daily caps per creator (UTC day): stock API requests, AI B-roll images,
    # and what those images may cost (local FLUX is free).
    smartedit_daily_stock_calls: int = field(
        default_factory=lambda: int(os.environ.get("SMARTEDIT_DAILY_STOCK_CALLS", "100"))
    )
    smartedit_daily_images: int = field(
        default_factory=lambda: int(os.environ.get("SMARTEDIT_DAILY_IMAGES", "20"))
    )
    smartedit_daily_image_usd: float = field(
        default_factory=lambda: float(os.environ.get("SMARTEDIT_DAILY_IMAGE_USD", "2"))
    )
    # How often the API deletes expired sources, renders and analyses (0 turns it off).
    retention_interval_seconds: float = field(
        default_factory=lambda: float(os.environ.get("RETENTION_INTERVAL_SECONDS", "300"))
    )

    def __post_init__(self):
        if self.app_env not in ENVIRONMENTS:
            raise ConfigError(f"APP_ENV must be one of {', '.join(ENVIRONMENTS)}.")
        if self.app_env == "production":
            if self.seed_demo_data:
                raise ConfigError("SEED_DEMO_DATA must be off in production.")
            if len(self.media_signing_key) < MIN_SIGNING_KEY_LENGTH:
                raise ConfigError(
                    "Set MEDIA_SIGNING_KEY to a random value of at least "
                    f"{MIN_SIGNING_KEY_LENGTH} characters (for example `openssl rand -base64 48`)."
                )
        elif not self.media_signing_key:
            key = (
                secrets.token_urlsafe(48)
                if self.app_env == "test"
                else development_key(self.media_dir)
            )
            object.__setattr__(self, "media_signing_key", key)
