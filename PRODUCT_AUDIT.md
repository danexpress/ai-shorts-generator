# Product Audit — AI Shorts Generator

Audited 2026-12-02 on branch `auto-post-queue`. No code changed. "UNVERIFIED" = not confirmed from code or a run.

## 1. Product summary

A web app that turns a creator's long video into vertical 1080×1920 Shorts with burned-in karaoke captions. It transcribes locally with Whisper, has Claude pick the strongest moments, and can publish the result to YouTube, TikTok, X and Instagram now, on a schedule, or through an auto-posting queue. A second mode ("Story Mode") builds narrated Shorts from a topic or pasted story.

**Core flow:** sign in (Google, or email/password if enabled) → New Project → upload MP4/MOV/WebM (or YouTube URL if `YOUTUBE_IMPORT=true`) → transcription (local Whisper) → Claude finds 3 candidate moments → creator trims/edits captions → render MP4 (FFmpeg) → download, or Review & publish → background worker posts and reports links.

## 2. Tech stack

- **Frontend:** static HTML + React via a bundled runtime, no build step (`frontend/`).
- **Backend:** Python ≥3.11, FastAPI, SQLAlchemy, uv (`backend/pyproject.toml`). Three processes: API, processing worker, social publishing worker (`Makefile`).
- **Database:** SQLite by default (`DATABASE_URL`); PostgreSQL support UNVERIFIED.
- **Storage:** local disk under `MEDIA_DIR` (`backend/media`). No S3/object storage.
- **Hosting:** none defined. No Dockerfile, CI, or deploy config in the repo.
- **AI models/APIs:**
  | Use | Model | Where it runs |
  |---|---|---|
  | Transcription | Whisper `small` (MLX on Apple silicon, else faster-whisper); optional WhisperX alignment | Local CPU/GPU |
  | Highlight detection | `claude-opus-5-5`, effort `high` (`HIGHLIGHT_MODEL`); `openai:` prefix allowed | Anthropic API |
  | Story scripts | `claude-opus-5-5`, effort `medium` (`STORY_MODEL`) | Anthropic API |
  | Story voice | Kokoro (local, default) or ElevenLabs `eleven_multilingual_v2` | Local / ElevenLabs |
  | Story images | FLUX.1-schnell via mflux (local, default) or OpenAI `gpt-image-2` | Local / OpenAI |
  | Social copy | Any OpenAI-compatible chat endpoint (`SOCIAL_COPY_API_URL/MODEL`) — no default model | Configured provider (UNVERIFIED which) |

## 3. Features

| Feature | Status |
|---|---|
| Google sign-in, cookie sessions, CSRF | Working |
| Email/password login (demo accounts) | Working, flagged "disable in production" |
| Upload video (30 s–3 h, ≤4 GiB) | Working |
| YouTube URL import (yt-dlp) | Partial — off by default (`YOUTUBE_IMPORT=false`) |
| Local transcription + transcript editing | Working |
| AI highlight detection + regenerate with guidance | Working (needs `ANTHROPIC_API_KEY`) |
| Clip trim/lengthen, caption editing, 3 caption styles, framing | Working |
| Render MP4 1080p/720p, SRT/ASS/TXT/JSON export | Working |
| Social account connect (YouTube/TikTok/X/Instagram) | Working in tests; live platforms UNVERIFIED |
| AI social copy, publish now / schedule / retry | Working in tests; live UNVERIFIED |
| Auto-posting queue (time slots) | Working in tests; browser + live UNVERIFIED |
| Story Mode (script, voice, images, scene editor, render) | Working (local models required) |
| Usage page (minutes this month) | Working |
| Account deletion | Working |
| Password reset / email verification | Missing |
| Billing / plans / checkout | Missing |
| Burned-in hook text, watermark, cover download | Stubbed (marked unavailable in UI, `frontend/README.md`) |
| Drive/Dropbox import | Missing |

## 4. Monetization

- **No payments.** No Stripe, checkout, plans, pricing page, or subscription webhooks anywhere in the code.
- **Usage limit only:** each user has `limit_minutes` (default 60/month, set at creation in `backend/app/auth.py:69`) and an `unlimited_usage` flag (`backend/app/db_models.py:52-53`). `Store.quota()` returns `402 MONTHLY_LIMIT_REACHED` (`backend/app/store.py:206-212`); usage is recorded in a ledger per project (`store.py:214`). No UI or API to change a user's limit — DB edit only.
- Usage counts **source video minutes**, not AI calls, renders, stories or posts.

## 5. Auth & accounts

- **Sign-up:** Google only, invite-gated: `BETA_INVITE_EMAILS` or `OPEN_SIGNUP=true` (`backend/app/auth.py:59`).
- **Login:** Google OIDC; email/password behind `ALLOW_PASSWORD_LOGIN` (default **true**). Five seeded demo users with password `DemoPass123!` when `SEED_DEMO_DATA=true` (default) — `backend/app/store.py:750-765`.
- **Password reset:** none. **Login rate limiting / lockout:** none found in `routers/auth.py`.
- **Sessions:** httpOnly cookies (15 min / 30 days) + CSRF token.
- **Account deletion:** `DELETE /v1/me` deletes projects, media, stories, social tokens and revokes platform access (`backend/app/account_deletion.py`).
- **Isolation:** every resource is loaded through ownership checks (`store.owned`, `owned_render`) returning 404 for other users; covered by tests.

## 6. Cost per job (one 10-minute video)

| Call | Paid? | Estimate |
|---|---|---|
| Whisper transcription | Local compute only | $0 API; CPU/GPU time |
| Claude highlight detection (`claude-opus-5-5`, $4/$20 per M tokens, `max_tokens` 16,000, SDK `max_retries=3`, plus 1 retry on unusable output) | Yes | ~5k input + up to 16k output (incl. thinking) ≈ **$0.05–0.35**; worst case 2 calls ≈ $0.70 (estimate) |
| Regenerate moments | Yes, each run | Same as above, **no limit or quota** |
| Social copy (1 call per platform) | Yes | Depends on configured provider — UNVERIFIED |
| X post | Yes | `X_COST_PER_POST` (plan-dependent) |
| YouTube/TikTok/Instagram uploads | Free (quota-limited) | $0 |
| Story: script / ElevenLabs / OpenAI images | Only if hosted providers chosen | Per-plan; default local = $0 |

**Unbounded or weakly bounded:**
- Source duration is **declared by the client** and used for the quota and the charge (`routers/uploads.py:42`, `jobs/worker.py:176`); no server-side probe of real duration was found → a user can declare 30 s and upload a 3-hour file.
- Analysis regeneration has no rate limit or charge.
- Story script/preview calls are only per-minute rate-limited (`story/service.py:297`), no monthly cap.

## 7. Reliability

- **Queues:** DB-backed jobs with leases; processing worker and publish worker poll SQLite (`backend/app/jobs/worker.py`, `social/worker.py`). No external queue.
- **Failures:** a crashed stage marks the job failed (retryable) and the worker continues (`jobs/worker.py:97`); creator can **Retry** a failed project. Publishing retries transient errors 4× with backoff (15 s → 15 min), holds for platform quotas, never blindly re-posts uncertain X/Instagram posts.
- **Timeouts:** OpenAI calls 600 s; signal analysis 3600 s; Story subprocesses 60–300 s. Anthropic SDK default timeout.
- **Retention cleanup** runs only on API requests (`store.tick()`, `store.py:843`) — no scheduler; with no traffic, files are not deleted.
- **Logging:** Python `logging` to stdout only. **No Sentry, metrics, alerting or tracing.**

## 8. Security & privacy

- **Upload validation:** MIME allowlist (mp4/mov/webm), ≤4 GiB, byte count must match declared size (`routers/uploads.py`). File contents not verified on upload.
- **Storage:** local disk `MEDIA_DIR`; media served via HMAC-signed links (30 min).
- **Retention:** source 24 h, renders 7 days (extended for scheduled posts), analysis 30 days, history 90 days (`config.py`).
- **Secrets:** none found in tracked files or git history (key-pattern search). `MEDIA_SIGNING_KEY` falls back to a hardcoded value (`config.py:22`). Social tokens are Fernet-encrypted (optional KMS). Git-ignored `autopost/client_secret.json`/`token.json` exist locally.
- **Rate limiting:** per-user per-minute limits on social and story actions (`social/accounts.py:53`). None on login, uploads, or analysis.
- **Abuse:** invite gate is the main control. No content moderation, no CAPTCHA.

## 9. Tests

Run on 2026-12-02: **all pass.** Backend `pytest`: 566 passed (4 min 41 s). Frontend mock-service suite (`frontend/tests.js`): 31 passed. Frontend controller/HTTP suite (`http-client.test.cjs`, including a live isolated FastAPI backend): 57 passed.

Covered: auth, ownership, uploads, captions, highlights (fake model), FFmpeg rendering, social adapters (mocked), scheduling, quotas, auto-posting, Story Mode, OpenAPI contract, frontend controller.
Not covered: real AI/provider calls, real platform posting, browser UI (optional Playwright smoke not run), load, Postgres.

## 10. Deployment

- Only local run instructions (`make run`, `make frontend`, `make worker`). No container, CI, or hosting config.
- Required env: `ANTHROPIC_API_KEY`, `GOOGLE_CLIENT_ID/SECRET`, `MEDIA_SIGNING_KEY`, `DATABASE_URL`, `MEDIA_DIR`, `CORS_ORIGINS`, public URLs, `SOCIAL_TOKEN_ENCRYPTION_KEYS`, platform credentials + `ENABLE_*_PUBLISHING`, `SOCIAL_COPY_API_*`.
- **Local-only today:** SQLite + local disk; MLX Whisper and FLUX need Apple silicon; Instagram needs a public HTTPS backend. The env templates are near-empty in the working tree (uncommitted edits).

## 11. Analytics & growth

- Only an internal `social_events` audit table. No analytics, emails, onboarding, landing page, SEO or referrals.

## 12. Legal

- **No Terms of Service, Privacy Policy or cookie notice** in the app. `docs/social-publishing.md:44` notes Google requires privacy/terms URLs for the OAuth consent screen.
- Platform compliance notes exist in docs: YouTube unverified projects post private; TikTok unaudited apps are `SELF_ONLY`; auto-posting's one-time TikTok consent may fail TikTok's audit.
- `yt-dlp` YouTube import remains in the codebase (off by default) — conflicts with YouTube ToS and the "own videos only" direction.

## 13. Top 10 gaps before charging customers

1. **No billing** — no checkout, plans or webhooks; limits set by hand in the DB.
2. **No production deployment** — no container, CI, hosting, object storage or production DB.
3. **Quota bypass** — duration is client-declared; verify it server-side.
4. **Unmetered AI spend** — regeneration and Story calls aren't counted.
5. **No Terms, Privacy Policy or cookie notice** — also blocks platform verification.
6. **Platform approvals not done** — YouTube/TikTok audits; live posting untested.
7. **Insecure defaults** — password login on, demo accounts with a known password, fallback signing key.
8. **No monitoring** — no error tracking or alerts.
9. **No password reset, login rate limiting or transactional email.**
10. **Traffic-dependent cleanup and shipped yt-dlp downloader.**
