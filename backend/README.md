# AI Shorts Generator backend

FastAPI implements the operations in [`../openapi.yaml`](../openapi.yaml). SQLAlchemy stores users, bearer tokens, projects, uploads, transcripts, analysis runs, jobs, idempotency keys, and usage entries. SQLite is the default database. Demo content is seeded once in an empty database.

## Run

From the repository root, run `make run`. It starts the API and the video processing worker together (the worker transcribes and analyzes uploads; without it projects would stay in *Transcribing*), and Ctrl-C stops both. Run `make worker` in a second terminal only for social publishing. Set `PROCESSING_MODE=demo` to use the simulated pipeline instead. To override the connection URL:

```sh
DATABASE_URL='sqlite+pysqlite:////absolute/path/to/ai-shorts.db' make run
```

The default file is `backend/ai_shorts.db`, independent of the current working directory. Relative SQLite paths resolve from `backend/` because the Makefile starts the server there. Open API docs at <http://127.0.0.1:8000/docs>; start the frontend in another terminal with `make frontend`.

`DATABASE_URL` accepts SQLAlchemy URLs. The engine, request-scoped sessions, ORM models, and queries use SQLAlchemy's cross-database APIs. SQLite connection settings are isolated in `app/database.py`. To use PostgreSQL later, install its DBAPI driver, configure a URL such as `postgresql+psycopg://user:password@host:5432/ai_shorts`, and apply schema migrations first. The default install includes SQLite's standard Python driver; a PostgreSQL driver is not included.

The first server start creates the schema. Demo rows are created only with `SEED_DEMO_DATA=true` (off by default, refused in production). Seeding runs once and only if no users exist; restarting does not overwrite or duplicate data. Schema changes require migrations: `create_all` creates missing tables but does not migrate existing ones.

Sources are uploaded files only (MP4, MOV or WebM). There is no URL or YouTube import, and no downloader is installed. Projects created by the old YouTube import keep working until their source expires.

Uploaded source videos are stored by default under `backend/media/sources/` using opaque filenames. Set `MEDIA_DIR` to change the storage root. Browser playback streams byte ranges through short-lived signed URLs, allowing seeking without downloading the whole file. Select a suggestion and choose **Render Short** to create a vertical 1080p MP4 (or call `POST /v1/projects/{id}/render` with resolution `720` or `1080`). By default the render fills the 9:16 canvas with a center crop (`framing: "crop"`) and burns in karaoke captions (see [Karaoke captions](#karaoke-captions)); `framing: "fit"` instead keeps the entire source frame and its proportions on black padding, and `captions: false` renders without captions. The backend stores rendered files under `backend/media/renders/` by default, exposes preview/download links in the project downloads, and removes rendered files after seven days or when the project is deleted. The bundled `imageio-ffmpeg` build is used by default (it includes libass, which burns in captions), falling back to an `ffmpeg` on your PATH. Captioned renders skip any FFmpeg without the libass `ass` filter, which some package-manager builds such as Homebrew's omit. Set `FFMPEG_BIN` to force a specific binary; for captions it must include libass. Media links are signed with `MEDIA_SIGNING_KEY`, which production requires (32+ random characters; see [Security defaults](#security-defaults)).

Use one application process with SQLite for local development. SQLite serializes writes, and demo jobs advance as API requests arrive. PostgreSQL can be used for a multi-process deployment after adding its driver and migrations.

## Demo accounts

Demo accounts exist only when `SEED_DEMO_DATA=true`, and signing in with them needs `ALLOW_PASSWORD_LOGIN=true`; both are off by default. For a local demo, put both in `backend/.env`. All seeded accounts use `DemoPass123!`. Passwords are individually hashed with Argon2id.

| Email | Access / seeded content |
| --- | --- |
| `maya@example.com` | Creator with ready, failed, and expired projects |
| `jon@example.com` | Creator with a separate private project |
| `ops@example.com` | Operator; cannot access other creators' content |
| `sam@example.com` | Revoked invitation; sign-in denied |
| `disabled@example.com` | Disabled account; sign-in denied |

These credentials are for local development only.

## Security defaults

`APP_ENV` is `development` (default), `test` or `production`. The API and both workers check their configuration at startup and refuse to run when it is unsafe:

| Setting | Default | Production |
| --- | --- | --- |
| `SEED_DEMO_DATA` | `false` | Must be off. Startup also fails if the database contains any of the demo accounts. |
| `ALLOW_PASSWORD_LOGIN` | `false` | Leave off; use Google Sign-In. |
| `MEDIA_SIGNING_KEY` | Development: a random key saved once in `MEDIA_DIR/.dev-media-signing-key` (owner-only) and shared by the API and workers. Test: a new random key per run. | Required, at least 32 characters (`openssl rand -base64 48`). There is no built-in fallback. |

**Uploads are measured on the server.** After the file is stored, `ffprobe` (or the bundled ffmpeg when ffprobe isn't installed) checks the container (MP4/MOV or WebM), the video codec (H.264, HEVC, VP8, VP9, AV1, MPEG-4 or ProRes), that there is an audio stream, that the first frame decodes, and that the real duration is 30 seconds to 3 hours. Rejected files are deleted (`415 UNSUPPORTED_MEDIA`, `422 SOURCE_TOO_SHORT`/`SOURCE_TOO_LONG`/`MEDIA_PROBE_FAILED`). The measured duration replaces the one the browser reported, and the processing-minutes quota and charge use it.

**Monthly AI allowance.** Regenerating moments, writing or rewriting a Story script, and each Story scene or full preview use one AI action. Each creator gets `AI_MONTHLY_ACTIONS` per calendar month (UTC, default 100; `users.ai_limit_monthly` overrides it per user; unlimited-usage users have no cap). Over the allowance the request returns `402 AI_LIMIT_REACHED`. A request refused before any AI work starts (rate limit, a job already running, a stale edit) is not charged; a Story script request is charged even when the model's answer is rejected, because its tokens were spent. Regenerating moments is also limited to 3 per minute, Story scripts to 6 and previews to 30. The first analysis of an upload is covered by its processing minutes. Token usage from every highlight and Story script model call (including failed ones) is stored in `ai_usage`, and `GET /v1/usage` and the Usage page show this month's actions and tokens.

**Retention runs on a schedule.** The API deletes expired sources (24 hours after processing), renders (7 days) and analyses (30 days) every `RETENTION_INTERVAL_SECONDS` (default 300; `0` turns the schedule off), as well as on requests.

**No URL import.** Sources are uploaded files only; the YouTube import and its yt-dlp dependency were removed.

## Authentication

Browsers sign in with **Google** (when configured) or, only while `ALLOW_PASSWORD_LOGIN=true` (off by default; for the demo accounts and local development), with email and password. Failed password logins are throttled: 5 failures for one email within 15 minutes lock that email, and 20 from one IP lock that IP, each for 15 minutes (`429 LOGIN_LOCKED` with `Retry-After`). Behind a reverse proxy, run uvicorn with `--proxy-headers` (and `--forwarded-allow-ips`) so the client IP is the visitor's, not the proxy's.

**Google Sign-In** is the OpenID Connect authorization-code flow with PKCE (`app/google_auth.py`):

1. `GET /v1/auth/google/start` stores a single-use state, nonce and PKCE verifier, binds them to the browser with a short-lived httpOnly cookie, and redirects to Google requesting only `openid email profile`. YouTube upload access is requested later, only when the creator connects YouTube (incremental authorization).
2. `GET /v1/auth/google/callback` consumes the state, exchanges the code, and verifies the ID token server-side: RS256 signature against Google's published keys (cached, refetched when Google rotates them), issuer, audience (our client ID), expiry, nonce, and a verified email. Nothing the browser sends about the user is trusted.
3. Users are found by Google `sub`. The first Google sign-in of an existing invited account links it by verified email; afterwards only `sub` is used, so email changes don't matter, and a different Google account can't take over a linked email. New accounts are created only for emails in `BETA_INVITE_EMAILS` (or anyone with `OPEN_SIGNUP=true`). Name and avatar are stored.
4. The browser returns to `FRONTEND_PUBLIC_URL`, with `?auth_error=<code>` on failure. Tokens never appear in URLs.

**Sessions** (`app/sessions.py`): a 15-minute access cookie (`shorts_session`) and a 30-day refresh cookie (`shorts_refresh`, sent only to `/v1/auth`), both httpOnly, `SameSite=Lax`, and `Secure` everywhere except a plain-HTTP localhost backend. `POST /v1/auth/refresh` rotates both. Each refresh token works once, and replaying a used one revokes the whole session; a second tab refreshing within 10 s gets `409 REFRESH_IN_PROGRESS` instead. Tokens are stored as SHA-256 digests. `POST /v1/auth/logout` revokes the session and clears the cookies.

**CSRF**: cookie-authenticated POST/PATCH/DELETE requests must send the session's `csrfToken` (returned by sign-in and `GET /v1/me`) in `X-CSRF-Token` and come from an allowed Origin (`CORS_ORIGINS` or `BACKEND_PUBLIC_URL`). The frontend keeps the token in memory only and stores nothing in browser storage.

**Account deletion**: Settings → *Delete account* (or `DELETE /v1/me` with `{"confirmEmail": "<the account email>"}`) permanently deletes the user and everything it owns in one transaction (`app/account_deletion.py`). That covers projects and their source/render/transcript files (processing and queued posts are cancelled first), captions, sessions and tokens, social connections with their encrypted platform tokens, publishing history, usage and events. Rows are found by following foreign keys from the user, so new tables are covered automatically. After the commit each platform is asked to revoke its access token; failures are listed in `notRevokedPlatforms` and shown to the user, but the stored tokens are deleted either way. Posts already published on platforms are not deleted. Cookie sessions need the CSRF token, and the session cookies are cleared.

**Bearer tokens**: password login also returns an `access_token` (1 hour, revocable with logout) for scripts and API clients; bearer requests don't use cookies or CSRF.

```sh
curl -X POST http://127.0.0.1:8000/v1/auth/google \
  -H 'Content-Type: application/json' \
  -d '{"email":"maya@example.com","password":"DemoPass123!"}'
```

### Setting up Google Sign-In

1. In Google Cloud Console → **APIs & Services → Credentials**, create an **OAuth client ID** of type **Web application**.
2. Authorized redirect URI: `BACKEND_PUBLIC_URL/v1/auth/google/callback`, for example `http://localhost:8000/v1/auth/google/callback` locally and `https://api.example.com/v1/auth/google/callback` in production. Google accepts plain HTTP only for `localhost`.
3. OAuth consent screen: app name, support email, privacy policy and terms URLs, scopes `openid`, `email`, `profile` (non-sensitive, so no verification review is needed for sign-in alone), and test users while in *Testing* mode. YouTube's `youtube.upload` scope is sensitive and needs Google's verification before public use; see [social publishing](../docs/social-publishing.md).
4. Set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `BACKEND_PUBLIC_URL`, `FRONTEND_PUBLIC_URL` and `CORS_ORIGINS` (see `.env.example`), and add invited emails to `BETA_INVITE_EMAILS`.
5. Serve the frontend and API from the same host so the browser sends the `SameSite=Lax` cookies. For example, use `localhost` for both locally (not `localhost` for one and `127.0.0.1` for the other), or `app.example.com` and `api.example.com` in production. When `apiBaseUrl` in `frontend/config.js` and `FRONTEND_PUBLIC_URL` use `localhost`, open the app at `http://localhost:3000`.

## Backend behavior

Uploaded videos are transcribed locally by the processing worker (MLX Whisper on Apple-silicon GPUs, faster-whisper elsewhere) (see [Transcription](#transcription)). Clip suggestions are the most engaging 20–40 s moments found by Claude in that transcript (see [Highlight detection](#highlight-detection)). Selected intervals are actually rendered with FFmpeg, with burned-in word-highlighted captions; face-aware framing and object storage are not implemented. With `PROCESSING_MODE=demo`, transcripts and suggestions are canned demo content and processing advances when API requests arrive; `HIGHLIGHT_MODEL=demo` keeps real transcription but uses the demo analyzer (no API key needed). Platform-specific social copy is available through the optional configured copy model; creators confirm the transcript before generating. YouTube URLs are actually downloaded when the opt-in feature flag is enabled.

It enforces ownership, invitations, one active job per creator, source limits, usage allowance, retries, cancellation, idempotency, and retention. Transcript JSON and clip output use portable SQLAlchemy JSON columns; ownership, job state, and usage use relational columns and constraints.

## Transcription

`make run` starts `app.jobs.worker` alongside the API. The worker claims processing jobs with a renewable lease, transcribes the source with [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (word timestamps, VAD filtering) outside any database transaction, and then runs analysis. Progress shown in the app is the real fraction of audio decoded. Canceling or deleting a project while it transcribes makes the worker discard its result.

- **Backend:** `WHISPER_BACKEND=auto` (default) uses [MLX Whisper](https://github.com/ml-explore/mlx-examples/tree/main/whisper) on the Apple-silicon GPU when available, and faster-whisper otherwise. MLX is installed automatically on Apple-silicon Macs. Set `WHISPER_BACKEND=faster-whisper` to force the CPU/CUDA path.
- **Speed:** measured on an M4 Pro with a 5-minute slice of a real 69-minute podcast, with word timestamps:

  | Backend / model | 5 min of audio | 69-min video (projected) |
  | --- | --- | --- |
  | MLX `small` (GPU, default on Macs) | 8 s | ~2 min |
  | MLX `large-v3-turbo` (GPU) | 14 s | ~3.5 min |
  | faster-whisper `small` (CPU int8) | 42 s | ~10 min |

  Through the app (decoding included), MLX `small` ran 10 minutes of that video in 17 s. Forcing faster-whisper onto all CPU cores was 5× slower than its default, so thread counts are left alone.
- **Model:** `WHISPER_MODEL` (default `small`; `tiny`/`base` are faster; `turbo` (`large-v3-turbo`), `medium` and `large-v3` are more accurate). On MLX the names map to `mlx-community` conversions, or give a Hugging Face repo directly. Models download on first use (`small` about 0.5 GB, `turbo` about 1.6 GB).
- **Device (faster-whisper):** `WHISPER_DEVICE=auto` uses an NVIDIA GPU (CUDA, float16) when present, otherwise CPU int8.
- **Long videos on MLX:** audio is decoded once and transcribed in about 5-minute chunks cut at the quietest moment near each boundary, so no word is split. The language is detected on the first chunk and kept, so set `WHISPER_LANGUAGE=en` if videos open with music. Progress updates after every chunk.
- **Tighter word timing:** `uv sync --extra align` then `WHISPER_ALIGN=whisperx` re-aligns words with WhisperX (wav2vec2 forced alignment). Words it cannot align keep their Whisper timing. The extra pulls in PyTorch and is not installed by default.
- **Transcribed once:** results are cached at `MEDIA_DIR/transcripts/<sha256 of source>.<model>.json` in the format `segments → words → {text, start, end, probability}`. Retries and identical uploads reuse the file. The cache file is deleted with the last project transcript that refers to it, so it follows the analysis retention policy.
- **Stored transcript:** the project transcript keeps the existing API shape (`segments[].words[] = {w, s, e}`); transcript edits, captions and analysis all read from it.
- **No speech:** symbol-only output (`♪`), Whisper's no-speech heuristic, and repetitive decoding loops are filtered. If nothing remains (silence, music only), the project fails with `NO_SPEECH`, which explains the problem and cannot be retried.
- **Logs:** the worker logs the transcription backend at startup, plus audio duration, transcription time and realtime factor, and cache hits. It warns at startup when no `ANTHROPIC_API_KEY` is set, because highlight detection (the next stage) needs one, or `HIGHLIGHT_MODEL=demo`.

## Karaoke captions

Captions are built from the stored transcript's word timestamps; they never trigger a new transcription.

1. **Chunking** (`app/captions/chunking.py`): the clip's words (those whose midpoint lies in the clip) are grouped into chunks of 1–3 words that fit at most 2 lines of about 15 characters. A chunk ends after punctuation (`. , ! ? ; :`), before a pause of 0.35 s or more, or when the next word would not fit; words are never split, and a single long word may take a line alone. Each chunk runs from its first word's start to its last word's end, extended to at least 0.3 s into neighbouring silence without overlapping. Filler words (`um`, `uh`, `er`, `hmm`…) are dropped by default. All of these rules are `ChunkOptions` defaults.
2. **Editing**: `GET /v1/projects/{id}/clips/{clipId}/captions` returns the clip's caption track, derived on the fly until it is first saved. `PATCH` the same path to change the style (`preset`), toggle `keepFillers`, replace the words (`chunks` — fix typos, nudge timing), or `reset` to the transcript. Edited words must stay in order, non-overlapping and inside the clip; chunk timing is recomputed from them. If the text of a chunk changes word count, the editor spreads the new words over the chunk's original time span and marks them `estimated`. Correcting the transcript afterwards marks a saved track `stale`; reset rebuilds it. Changing filler handling on an edited track requires a reset, because it re-chunks the words.
3. **Clip length**: `PATCH /v1/projects/{id}/clips/{clipId}` with `start` and `end` (seconds in the source) moves a suggested clip; `reset: true` restores the AI's timing. The clip keeps the AI's original times as `aiStart`/`aiEnd` until it is reset, renders use the new range, and its captions are rebuilt from the transcript for it (keeping style and filler choice). Clips must be 3–180 s and are clamped to the source. Hand-edited captions are only replaced with `resetCaptions: true`; otherwise the request fails with `409 CAPTIONS_EDITED`, so the editor can ask first.
3. **Rendering** (`app/captions/formats.py`): an ASS file on a 1080×1920 canvas has one event per word. The whole chunk is shown and the word being spoken gets the active colour (and optional pop scale), so exactly one word is highlighted at a time. The renderer burns it in with libass, using only the bundled fonts in `app/captions/fonts/` (Montserrat, SIL Open Font License). Lines are measured with the font's glyph widths and shrunk if they would leave the safe zone. Each render stores a snapshot of its captions; the project downloads then include matching `.srt` (plain cues, one per chunk) and `.ass` files for that render.
4. **Preview**: the editor overlays the same chunks on the source video in the browser, following the video clock each animation frame, with the preset's colours and sizes.

### Caption presets

Presets live in `app/captions/presets.py`: Clean Bold (default: white Montserrat ExtraBold, thick black outline, spoken word yellow), Creator Pop (uppercase Black, spoken word green and 115%) and Minimal Highlight (SemiBold, upcoming words dimmed). Every visual value of a style is a `CaptionPreset` field; chunking rules are shared by all presets, so switching style never re-chunks or loses edits.

To add a preset:

1. If it needs a new font, add the `.ttf` to `app/captions/fonts/` (and `frontend/fonts/` plus an `@font-face` in `frontend/app.css` for the preview). Use a font whose licence allows embedding, and keep its licence file alongside it.
2. Add a `CaptionPreset(...)` entry to `PRESETS` with a unique `id`, the `font_file`, the font's full name as `font_name` (check it with fontTools: name ID 4), colours as `#RRGGBB`, and sizes in pixels on the 1080×1920 canvas. `position` is the vertical centre of the caption block as a fraction of the height (0.67 sits above the platforms' bottom overlays).
3. Run `make test`: `test_every_preset_fits_the_safe_zone` checks the font file exists and a worst-case two-line caption stays inside `SAFE_ZONE`. The new preset appears in `GET /v1/caption-presets` and in the editor automatically.

## Highlight detection

The worker's analysis stage sends the stored transcript to the Claude API and stores the answer as the project's suggestions, so the existing **Best moments → Preview → Render** flow is how a creator picks one: the chosen window is cut, center-cropped to 9:16 and captioned (Karaoke captions above). Nothing is re-transcribed.

1. **Prompt** (`app/highlights/prompt.py`): the transcript is sent as sentence lines `[start-end] text`, wrapped in a `<transcript>` block marked as data, followed by the creator's goal, note and topics to avoid. The model returns up to `HIGHLIGHT_CANDIDATES` (3) moments ranked best first, as structured JSON (`output_config.format` with a JSON schema): `{"candidates": [{"start", "end", "hook", "reason", "score"}]}`, score 0–10.
2. **Validation** (`app/highlights/validate.py`): every candidate is type-checked; timestamps must fall inside the video and the score in 0–10. Start and end are then snapped to sentence boundaries (sentences end at `. ! ?` or a pause of 1 s); length is brought into 20–40 s by adding or dropping whole sentences, falling back to word boundaries only for run-on speech, and a little padding is taken from the surrounding silence. Clips therefore never start or end mid-word. Overlapping candidates keep the higher score. If nothing valid comes back (bad JSON, a refusal, truncation, or only invalid candidates), the request is retried once with the problems listed; a second failure ends the job as `ANALYSIS_FAILED` (retryable).
3. **Long videos** (`app/highlights/transcript.py`): a transcript estimated above `HIGHLIGHT_WINDOW_TOKENS` is split into windows that overlap by 45 s (longer than any clip, so a moment on a window edge appears whole somewhere). Each window yields candidates; a final request compares all of them side by side and re-ranks them.
4. **Optional signals** (`HIGHLIGHT_SIGNALS=true`, off by default; `app/highlights/signals.py`): FFmpeg's `ebur128` measures momentary loudness and `scdet` finds scene changes. Each candidate's score moves by at most ±1.25 points for being louder or more visually dynamic than the rest of the video, then candidates are re-sorted. The adjustment is shown on the suggestion card.
5. **Results and failures**: suggestions show one *Engagement* score (score × 10). A video with too little speech, or where the model finds no usable moment, ends as `NO_HIGHLIGHTS` with an explanation and no retry. Missing credentials, rate limits and outages end as retryable `ANALYSIS_FAILED`; retrying re-runs only analysis.
6. **Logs**: each request logs model, latency, input/output/cached tokens, stop reason and request ID; each job logs the total calls, tokens and estimated cost (prices in `app/llm.py`).

Requests use `client.beta.messages.create` with effort `HIGHLIGHT_EFFORT` (default `high`), the transcript as a cached prefix (retries and re-ranking reuse it), and, on models that support it, the server-side refusal fallback (`fallbacks: "default"`; `HIGHLIGHT_FALLBACKS=off` disables it). Credentials come from `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or an `ant auth login` profile.

### Changing the model or prompt

- **Model**: set `HIGHLIGHT_MODEL` (default `claude-opus-5-5`; e.g. `claude-sonnet-5-5` is cheaper, `claude-haiku-5-5` cheapest) and restart `make run`. The model name is saved with every analysis run. Add a new model's prices to `PRICES` in `app/llm.py` for cost logging (unknown models log tokens only), and to `FALLBACK_MODELS` only if it accepts server-side fallbacks. Tune `HIGHLIGHT_EFFORT` alongside the model: lower effort is faster and cheaper. To use OpenAI instead of Claude, prefix the model with `openai:` (e.g. `HIGHLIGHT_MODEL=openai:gpt-5.5`, or `openai:gpt-5.4-mini` for cheaper); it uses `OPENAI_API_KEY` and the Responses API (`app/llm_openai.py`). Effort `xhigh`/`max` map to OpenAI's `high`, and OpenAI calls log tokens only (no prices).
- **Prompt**: edit `SYSTEM`, `GUIDANCE`, `RETRY` or `RERANK_SYSTEM` in `app/highlights/prompt.py`, keeping the `{min_seconds}`, `{max_seconds}` and `{count}` placeholders and the output schema in sync with `parse_candidates`. Bump `PROMPT_VERSION`; it is stored with each run (shown as *prompt* in the suggestions footer) so results can be traced to the prompt that produced them.
- **Clip length / count**: `highlight_min_seconds` / `highlight_max_seconds` in `app/config.py` and `HIGHLIGHT_CANDIDATES`; the prompt and validation both read them.
- Run `make test` afterwards: `tests/test_highlights.py` covers validation, snapping, retries, windowing, signals and the request shape with a mocked LLM.

## Story Mode

Story Mode turns a topic ("a lighthouse keeper who finds a message in a bottle") or a pasted story into a narrated Short. The pipeline goes script → voice → render, and in the web app it's New Project → **Story** (see the [frontend README](../frontend/README.md#story-mode)). The demo tone voice appears in the voice picker only when `STORY_TTS_PROVIDER=demo`.

1. **Request** (`POST /v1/stories`): either a topic (3–300 characters) or a pasted story (40–6,000 characters), plus a genre, a target length of 30, 45 or 60 seconds, and an optional tone (each genre has a default tone).
2. **Prompt** (`app/story/prompt.py`): the rules are:
   - a hook of at most 7 words (under 3 seconds spoken), which also opens the first scene;
   - short spoken-style sentences;
   - a word budget of 130–150 words per minute of the target length;
   - a clear ending or twist;
   - no real people's names and no copyrighted characters or brands.

   A pasted story is adapted and tightened but never given new events, and a short one is never padded. The topic or story is sent as a cached block marked as data, followed by the length, word budget, scene count and tone. The answer is structured JSON: `{"title", "hook", "scenes": [{"id", "narration", "visual_description", "mood"}], "estimated_seconds"}`.
3. **Validation** (`app/story/script.py`):
   - Every field is checked: it must be present and non-empty, within its length limit, with 1–12 scenes and at most 400 words.
   - Scene ids are renumbered, and `estimated_seconds` is recomputed at 140 words per minute plus a 0.25 s pause between scenes, so the model's own estimate is never trusted.
   - **Structural problems** (or invalid JSON, a refusal, a truncated answer) are retried once with the problems listed; a second failure returns `SCRIPT_FAILED`.
   - **Timing problems** (hook too long or not first, outside the word budget, over 60 s) are also retried once. If the second answer still has them, it is accepted and the problems are shown to the creator as warnings.
4. **Timing:** at 140 wpm the top of the 150-wpm budget would run past 60 s once pauses are added, so the 60-second budget is capped at 120–135 words. The real length is measured on the generated audio in the voiceover step.
5. **Editing:**
   - `PUT /v1/stories/{id}/script` saves the creator's edits. Structure is enforced (`INVALID_SCRIPT` explains what's wrong), but timing only produces warnings.
   - `POST …/script/regenerate` writes a new version; with `shorten: true` it rewrites the current script shorter.
   - Both take the story's `revision`, so an edit made in another tab is never overwritten (`STALE_REVISION`).
6. **Project file:** each story is a `story_projects` row whose JSON `document` holds:
   - the request, script, source (generated or edited), model, prompt version and usage;
   - empty `voice`, `timings`, `background`, `music` and `style` slots for the later steps.

   Deleting the account deletes its stories.
7. **Cost and caching:**
   - Scripts are cached by a content hash of the prompt version, model, effort and request (`MEDIA_DIR/story-cache/scripts/`), so asking again for the same script is free. Regenerating uses a new variant key.
   - Each call logs latency, tokens and cost, and the usage is saved in the document.
   - A script typically takes 10–20 s and about $0.03–0.04 with `claude-opus-5-5` at medium effort. Generation is limited to 6 per creator per minute.

Settings: `STORY_MODEL` (default `claude-opus-5-5`; `demo` writes a canned script offline), `STORY_EFFORT` (default `medium`) and `STORY_FALLBACKS`. They use the same credentials and shared client (`app/llm.py`) as highlight detection; `STORY_MODEL=openai:<model>` uses OpenAI the same way.

### Voiceover

`POST /v1/stories/{id}/voice` with `{revision, provider, voice, speed}` queues the voice; the processing worker started by `make run` generates it in the background (it also runs with `PROCESSING_MODE=demo`). Poll `GET /v1/stories/{id}`: the status goes `voicing` → `voiced` (or `voice_failed`, with a readable `voiceJob.error`), and `voiceJob.progress` counts finished scenes. `POST …/voice/playback` returns a 30-minute signed link to the WAV for the preview player.

1. **Providers** (`app/story/tts/`; `GET /v1/story-voices` lists them with their voices, speed range and default speed):
   - **Kokoro**, the default (`STORY_TTS_PROVIDER=kokoro`). It's free, runs locally, and is installed by `make install`/`make run` through the `kokoro` extra (`EXTRAS=` skips it). The first voice downloads the model from Hugging Face (about 330 MB). Twelve English voices are offered. It returns word timestamps and needs about 9 s for a 35 s voiceover on Apple silicon.
   - **ElevenLabs** (hosted). Set `ELEVENLABS_API_KEY`; optionally `ELEVENLABS_MODEL` (default `eleven_multilingual_v2`) and `ELEVENLABS_VOICES="voice_id:Label,..."` (by default a few premade voices, which depend on your account). It uses the character-timestamp endpoint, sends neighbouring scenes as `previous_text`/`next_text` so intonation flows, and is billed per character: set `ELEVENLABS_COST_PER_1K_CHARS` to your plan's price for the cost logs.
   - **Demo** produces tones instead of a voice, for tests and offline use.
2. **Speed:** each provider has a range and a default. At 1.0 Kokoro reads about 180–200 words per minute, while scripts are planned at 130–150, so its default is 0.8. The real length is measured on the audio, never assumed.
3. **Per scene:** each scene is spoken separately, decoded to 48 kHz mono, and trimmed of edge silence below −45 dBFS, keeping a 40 ms lead and an 80 ms tail.
4. **Joining:** scenes are joined with exactly 0.25 s of silence between them.
5. **Loudness:** gain, then a peak limiter, corrected from the measured result until within 0.5 LU of **−14 LUFS**, with true peaks around −1.5 dBTP. Plain `loudnorm` came out 1–2 LU quiet on speech. Measured on a real Kokoro voiceover: −14.3 LUFS, −1.2 dBTP.
6. **Word timings** are always the script's own words (`app/story/timing.py`). The timing source is chosen in this order:
   1. the provider's timestamps;
   2. WhisperX forced alignment of the known text (`WHISPER_ALIGN=whisperx`);
   3. Whisper transcription of the audio;
   4. an even spread by word length.

   The source's words are matched to the script's, so "3" spoken as "three" keeps the caption "3"; unmatched words are spread over the gaps. Every word has its scene id, and each scene has its start and end in `voice.scenes`, which is also saved as the story's `timings`.
7. **Cache and cost:**
   - Each scene's audio and timings are cached by a hash of the provider, model, voice, speed and text (`MEDIA_DIR/story-cache/tts/`). Editing one scene re-speaks only that scene, and asking for the same voice again is free.
   - Logs and the story's usage record the time, characters, billed (uncached) characters and cost. Kokoro's output varies by a few hundred milliseconds between runs, and the cache keeps a story's voice stable.
8. **Too long:** if the voiceover runs over 60 s, `voice.tooLong` is set and a warning asks the creator to shorten the script (`POST …/script/regenerate` with `shorten: true`). The audio is never cut.
9. **Staleness and safety:**
   - Changing a scene's narration marks the voice `stale`; title or visual edits don't.
   - The script can't be edited while the voice is generating (`STORY_BUSY`), and a newer request, or deleting the story, discards an in-flight result.
   - Unavailable providers (network, rate limit, 5xx) retry up to 3 times with backoff; rejected text fails at once.
   - Deleting a story or the account deletes its voice files (`MEDIA_DIR/stories/<id>/`).

### Background, captions, music and render

`POST /v1/stories/{id}/render` takes `{revision, background, music, captionPreset, captions, titleCard, voiceStale}` and queues the render, which the processing worker turns into a finished Short. Every included scene needs a voice that matches its current text and voice: without `voiceStale: true` the render is refused with `VOICE_REQUIRED` (nothing voiced yet) or `VOICE_STALE` (a scene changed since); with it, the render speaks those scenes first. `GET /v1/story-assets` lists what can be picked; `GET /v1/stories/{id}/renders` lists the results with playback and download links.

1. **Backgrounds** (`app/story/visuals.py`, `GET /v1/story-assets`):
   - **Bundled loops:** five original loops generated by FFmpeg on first use (slow drifting gradients with film grain, played forward then backward so they loop seamlessly). They are about 1–2 MB each, cached under `MEDIA_DIR/story-cache/backgrounds/`, with no stock footage involved. Each genre preselects one (`default_background` in its template).
   - **Your folder:** video files in `STORY_BACKGROUNDS_DIR` (default `MEDIA_DIR/story-library/backgrounds/`). Add royalty-free or self-made loops there.
   - **Your library:** the creator's own uploaded videos, while their source is retained.

   Clips are scaled and center-cropped to 9:16 by the same filter as clip renders (`renderer.fill_filter`), then looped or trimmed to length. Only your own clips are slightly darkened (`eq` brightness, gamma and saturation) so white captions stay readable; the bundled loops are dark by design.
   **AI pictures per scene (v2):** a fourth kind of background, described below.
2. **Captions:**
   - The voiceover's words go through the existing karaoke caption module unchanged: `chunk_words` (1–3 words per chunk), `apply_min_duration`, then `build_ass` with the chosen preset (active-word highlight, safe-zone fitting).
   - Fillers are kept, since a scripted "hmm" is spoken on purpose.
   - The caption snapshot is saved with the render, so SRT/ASS exports work as for clips.
3. **Title card** (`app/story/titlecard.py`): the title (`titleCard: "title"`, the default), the hook (`"hook"`) or nothing (`"none"`).
   - It shows for the first 2 seconds in the upper third, above the captions, on one translucent box.
   - It's in the preset's font at the largest size (124 down to 80) that fits in three lines inside the safe zone; a longer title is cut with an ellipsis.
4. **Music** (`app/story/music.py`, optional): tracks are files in `STORY_MUSIC_DIR` (default `MEDIA_DIR/story-library/music/`); none are bundled.
   - Each track is measured, then set **18 dB under the narration** (−32 LUFS under the −14 LUFS voice).
   - After the last word it swells back up by 8 dB and fades out, and it loops if it's shorter than the Short.
   - Ducking follows the voice timeline instead of a sidechain compressor: scenes are only 0.25 s apart, and a compressor would pump in every pause.
5. **Render** (`app/story/pipeline.py`): scene by scene, then joined. See [Scene editor](#scene-editor) for how the clips are cached.
   - Each included scene becomes its own clip: its picture with pan/zoom (or the looping background), its stretch of voice and its burned-in captions. A clip lasts its speech plus the 0.25 s pause, rounded up to whole frames.
   - The clips are joined without re-encoding, with hard cuts between scenes. The first 2 seconds are re-encoded with the title card, and a 0.8 s outro of the last scene's picture follows, kept at or under 60 s whenever the voice is.
   - The audio track is built once from the scenes' cached speech, normalized to about −14 LUFS and mixed with the music.
   - Output: 1080×1920, 30 fps, H.264 (yuv420p, CRF 21, no B-frames so the parts join cleanly) and 48 kHz stereo AAC at 192 kb/s, with `+faststart`.
6. **Where renders live:** each render is an ordinary `RenderRecord` on a hidden project (`sourceType: "story"`, left out of `GET /v1/projects`). Downloads, SRT/ASS exports, render retention (`render_retention_days`) and **Review & publish** therefore work unchanged.
   - The publishing-copy context is the narration itself, marked as verified, so creators can generate platform copy without a transcript review.
   - Deleting the story deletes its renders and cancels queued posts, as deleting a project does.
7. **Re-rendering:** the render settings are saved in the story document (`background`, `music`, `style`) and returned as `renderSettings`, so the next render starts from them. Changing only the background, music or style re-renders without re-writing the script or re-speaking the voice; both come from the cache.

Measured end to end with no mocks (a topic → `claude-opus-5-5` → Kokoro `bm_fable` → the midnight loop with music):
- **Script:** 22 s.
- **Voice:** 11 s, for 44.3 s of audio at −14.6 LUFS.
- **Render:** 3.9 s, for a 45.1 s, 7 MB Short.
- **Re-render:** 2.5 s, with the script and voice served from the cache.

### AI pictures per scene (v2)

Choose **AI pictures** as the background (`{"kind": "ai", "id": "flux"}`) and every scene without its own image gets a picture drawn from its `visual_description`, shown with a slow pan or zoom.

1. **Prompts** (`app/story/scene_images.py`) combine:
   - the scene's description and mood;
   - the genre's `image_style` (e.g. mystery: *moody cinematic film still, fog and deep shadows, muted teal and amber palette*);
   - fixed rules: a vertical composition with room for captions, no text or logos, and no real or famous people.

   Every scene uses the same base seed, offset by the scene's id (not its position), so a story's pictures look like one film and reordering keeps every picture. *Regenerate* on a scene rolls a new seed for that scene only.
2. **Engines** (`app/story/images/`):
   - **FLUX.1-schnell**, the default (`STORY_IMAGE_PROVIDER=flux`). It's free and local on Apple silicon via mflux, Apache-2.0 licensed, and installed by `make install` (the `images` extra).
     - The first picture downloads a 4-bit build of about 9.6 GB (`FLUX_MODEL`, default `mflux-community/flux-1-schnell-mflux-q4`).
     - Pictures are `FLUX_SIZE` (default 576×1024) in 4 steps. On a 24 GB M4 Pro that was already deep in swap, one took **59 s** at 576×1024 and 163 s at 768×1344, so an 8-scene story takes several minutes the first time. It is much faster with memory to spare.
   - **OpenAI images** (hosted). Set `OPENAI_API_KEY`; `OPENAI_IMAGE_MODEL` defaults to `gpt-image-2`, because `gpt-image-1` was retired on 2026-10-23.
     - `OPENAI_IMAGE_SIZE` (default `1024x1536`) and `OPENAI_IMAGE_QUALITY` (default `medium`) are passed through as-is. Check them against OpenAI's current docs: this adapter has been tested only against a mocked API.
     - Set `OPENAI_COST_PER_IMAGE` to your price for the cost logs.
   - **Demo** draws gradients instead of AI pictures, for tests and offline use. It's shown only when it's the default.
3. **Motion** (`app/story/pipeline.py`):
   - Each picture fills its scene's clip with `zoompan` on a 1.5× overscanned frame, so the motion stays smooth.
   - The motion comes from the scene's visual style: a push in, a pull out, a drift right, a drift up, none, or *varied*, which picks one by scene id.
   - Pictures are lightly darkened so captions stay readable.
4. **Cache:** pictures are cached by engine, model, size, prompt and seed (`MEDIA_DIR/story-cache/images/`).
   - Re-rendering, or changing the music, captions or title card, reuses them.
   - Editing one scene's *What we see* redraws only that scene.
   - `newImages: true` (*Draw new pictures* in the editor) re-rolls every seed.
5. **Progress and errors:**
   - While scenes are voiced and drawn, `renderJob.progress` runs from 0 to 0.8; joining the clips is the last 20%.
   - An engine that's busy or out of memory is retried up to 3 times (`IMAGES_UNAVAILABLE`); a refused prompt fails at once (`IMAGE_FAILED`) with the engine's message.
   - The drawing time, the number drawn and the cost are part of the story's `usage`.
6. **Thumbnails:** after a render, `POST /v1/stories/{id}/images/links` returns 30-minute signed links to each scene's picture (`GET /v1/story-images/{story}/{scene}`), and the editor shows them above the final preview.

### Scene editor

The story page is a light editor for fixing what the automation got wrong: scene text, trim, order, pictures, voice and style. It is not a timeline editor. A video is the script's list of scenes; `app/story/scenes.py` adds editor fields to each one:

| Field | Meaning |
| --- | --- |
| `enabled` | `false` leaves the scene out of previews and renders (at least one stays on) |
| `trimStart`, `trimEnd` | Seconds into the scene's speech; snapped to whole words (a word partly outside is dropped). New narration resets them |
| `image` | `{"assetId"}` from the story's image library, or `null` for the background or an AI picture |
| `voicePreset`, `stylePreset` | Override the video defaults (`defaults` in the story) |
| `take` | Bumped by *Regenerate*: a new AI picture seed and a fresh voice take for that scene only |

Scene ids are stable: reordering moves scenes and never renumbers them, and saving the whole script keeps each scene's editor fields by id.

**API** (all edits take the story's `revision`; each returns the story):

| Call | Does |
| --- | --- |
| `PATCH /v1/stories/{id}/scenes/{scene}` | Edit any of the fields above, plus `narration`, `visual_description`, `mood` |
| `PUT /v1/stories/{id}/scene-order` | `{"order": [ids]}`; never re-renders a scene |
| `POST …/scenes/{scene}/duplicate`, `DELETE …/scenes/{scene}?revision=` | Duplicate after itself; delete |
| `POST …/scenes/{scene}/undo` | Restore the scene's previous version (last 20 kept per scene), with its cached outputs |
| `POST …/scenes/{scene}/regenerate` | New take of one scene, queued for a preview |
| `POST …/scenes/{scene}/preview`, `POST /v1/stories/{id}/preview` | Queue a 540×960 preview of one scene, or of the whole video |
| `PATCH /v1/stories/{id}/settings` | Title, hook, default voice and style presets, background, music, caption style, captions, title card |
| `POST /v1/stories/{id}/voice-sample` | `{"preset", "sceneId"}`: speaks the scene's first sentence (or a fixed line) and returns a link |
| `GET`/`POST /v1/stories/{id}/images` | The image library; upload an image |
| `GET /v1/story-presets` | Voice and style presets, with availability |

The story also returns, per scene in `scenes`: word count and estimated seconds, voice state (`ready`, `stale` after a text or voice change, `missing`, `none`), the speech length and trimmed length, each word with its time and whether the trim keeps it, the thumbnail, the image's source and licence, the preview state and link, the last preview error and how many undo steps there are. `totalSeconds` is the video's length.

**Never reusing old audio:** a scene's speech is looked up by a hash of its text, voice and take, so changed text can only ever find its own audio. The `stale` flag is what the editor shows; nothing silently falls back to the old take.

**Caching** (`MEDIA_DIR/story-cache/segments/` and `previews/`): a scene's clip is keyed by its speech, trim, picture, style, captions setting, quality and length, and by nothing about its position.
- Editing one scene re-renders that scene only; changing the default voice or style re-renders the scenes that follow the default.
- Reordering re-renders no scene; only the 2-second title head and the outro are redone if the first or last scene changes.
- Undo puts back an earlier version whose clip is usually still cached.
- `lastAssembly` in the story document records which scene clips the last render encoded and which came from the cache.

**Previews** run in the processing worker with status `previewing`, which does not lock editing and does not change the story's revision, so autosave keeps working while they run. Queued previews wait while a voice or render job runs, then continue. A failed preview is reported on its scene (`error`) and the queue carries on.

**Presets** are JSON: `app/story/presets/voices.json` (provider, voice, speed) and `styles.json` (caption preset, optional `font`, `textColor` and `activeColor`, and `motion`). Set `STORY_PRESETS_DIR` to a folder with your own `voices.json` and/or `styles.json` to replace them. They are validated when the server starts, and a bad file fails startup with the reason. The demo voices are listed only when `STORY_TTS_PROVIDER=demo`.

**Images:**
- Uploads (`POST /v1/stories/{id}/images`, the raw PNG, JPEG or WebP as the body, up to 15 MB) must confirm the rights (`rightsConfirmed=true`) and name a licence: `own`, `licensed` or `cc-by` (both need `credit`), or `cc0`. An optional `sourceUrl` is stored as given; nothing is fetched.
- Each upload is decoded and re-encoded as a PNG of at most 2,160 px on its long side and at least 320 px on its short side, which drops its metadata (EXIF, GPS). Its SHA-256, size, licence, credit and uploader are kept in the story's `assets`.
- AI pictures drawn for the story can be picked for another scene; picking one copies it into the library with licence `ai-generated` and the engine's name.
- A story holds at most 60 images. They live in `MEDIA_DIR/stories/<id>/assets/` and are deleted with the story or account. Images, previews and samples are served through 30-to-60-minute signed links (`/v1/story-files/…`).

### Adding an image provider

Subclass `ImageProvider` (`app/story/images/base.py`) and register it in `PROVIDERS` (`app/story/images/__init__.py`).
- Implement `generate(prompt, seed, destination)`, writing a PNG or JPEG.
- Optionally override `size`, `model`, `cost_per_image` and `unavailable_reason()`.
- Raise `ImageUnavailable` for failures worth retrying and `ImageFailed` for refused prompts.
- Bump `version` when its output for the same prompt and seed changes.

Prompts, caching, motion, cost logging and thumbnails are handled for every provider. `tests/test_story_images.py` tests an HTTP provider against a mocked API.

### Cost, time and cache

- **Every step reports its own figures.** Each story's `usage` has the latest run of each step plus a running total, and the editor shows them under the stepper:
  - **Script:** seconds, input/output/cached tokens and cost; a cache hit is marked `cached` and is free.
  - **Voice:** seconds, characters and *billed* (uncached) characters, and cost.
  - **Render:** seconds; rendering is local, so it's free. Voice samples with a paid engine add their cost to the total.
  - **Total:** `totalCostUsd` adds up every paid call the story has made, including regenerations.
- **The same figures go to the logs,** one line per LLM call and per finished step, e.g.:
  - `Story script written in 22.0s (mystery, 45s); LLM 1 call(s), … $0.0406`
  - `Story voice: 5 scene(s), 44.3s of audio in 11.4s (kokoro/bm_fable, 0 cached), 581 characters billed, $0.0000, …`
  - `Rendered story: 45.1s at 1080p … in 3.9s`
- **Cache:**
  - Scripts, scene audio and generated loops live in `MEDIA_DIR/story-cache/`, addressed by content hash.
  - Every hit refreshes an entry. The processing worker prunes entries unused for `STORY_CACHE_DAYS` (default 30; `0` keeps everything), at most hourly and only while idle.
  - Because entries are shared by content, deleting a story or account removes its voiceovers and renders straight away, but its cached scene audio can stay until that pruning.

### Adding a voice provider

Subclass `TTSProvider` (`app/story/tts/base.py`) and register it in `PROVIDERS` (`app/story/tts/__init__.py`):

```python
class MyProvider(TTSProvider):
    id, label = "mytts", "My TTS"
    speed_range, default_speed = (0.8, 1.2), 1.0

    @property
    def cost_per_character(self):  # USD, for cost logs; 0 for local engines
        return 0.00015

    def unavailable_reason(self):  # shown in the voice picker; None when usable
        return None if self.settings.my_tts_key else "Set MY_TTS_KEY to use My TTS."

    def voices(self):
        return [Voice("narrator", "Narrator", "Calm · male")]

    def synthesize(self, text, voice, speed, destination, context):
        destination.write_bytes(call_my_api(text, voice, speed))  # any format FFmpeg reads
        return Speech(words=None, characters=len(text))  # None: aligned automatically
```

Raise `TTSUnavailable` for failures worth retrying (network, quota, outage) and `TTSFailed` when the text or voice is rejected. Return word timestamps (`[{"text", "start", "end"}]`, seconds from the file's start) when the API has them. Otherwise return `words=None` and the timing fallbacks above apply. Trimming, pauses, loudness, caching and cost logging are handled for every provider. Bump the class's `version` when its output for the same input changes, so cached audio isn't reused. `tests/test_story_voice.py` shows how to test an HTTP provider against a mocked API.

### Adding a genre template

Add a file to `app/story/genres/`, for example `scifi.py`:

```python
from . import Genre

GENRE = Genre(
    id="scifi",
    label="Sci-fi",
    guidance="One strange technology, one human cost, and a final reveal that changes its meaning.",
    default_tone="wonder with an edge",
    moods=("curious", "uneasy", "awed", "haunting"),
    order=60,
)
```

It's discovered automatically and appears in `GET /v1/story-genres`, ordered by `order`. `guidance` is sent to the model with every script in that genre. Bump `PROMPT_VERSION` in `app/story/prompt.py` if existing scripts in that genre should not be served from the cache. Run `make test`: `tests/test_story_script.py` checks every genre's template and that demo scripts fit each length.

## Modules and checks

- `app/database.py`: configurable engine and request transactions; SQLite options only.
- `app/db_models.py`: SQLAlchemy tables and constraints.
- `app/store.py`: database operations, seed content, simulated jobs, usage, retention.
- `app/routers/`: auth, upload, project, media, render, transcript, analysis, and usage APIs.
- `app/renderer.py`: FFmpeg vertical MP4 rendering.
- `app/transcription/`: faster-whisper transcriber, optional WhisperX alignment, transcript cache.
- `app/jobs/worker.py`: leased processing worker for real transcription and analysis.
- `app/llm.py`: shared Claude client (structured JSON output, prompt caching, error mapping, token and cost logging) and the retry-once helper.
- `app/story/`: Story Mode genre templates, script prompt, validation and timing, content-hash cache, story service; `tts/` voice providers, `audio.py` scene joining and loudness, `timing.py` word timings, `voice.py` the voiceover pipeline, `visuals.py` looping backgrounds, `images/` AI image providers, `scene_images.py` per-scene prompts and picture cache, `titlecard.py` title card and captions, `music.py` music bed, `scenes.py` the scene editor's edits and undo, `presets/` voice and style presets (JSON), `production.py` turning scenes into render plans, `pipeline.py` per-scene clips, previews and the final join, `worker.py` background voice, render and preview jobs.
- `app/highlights/`: Claude prompt, candidate validation and sentence snapping, transcript windows, optional loudness/scene signals.
- `app/captions/`: chunking, presets, glyph measurement, ASS/SRT writers and caption-track service; `app/routers/captions.py` exposes presets and per-clip tracks.
- `app/auth.py`, `app/models.py`, `app/config.py`, `app/main.py`: authentication, schemas, settings, and app lifecycle.

Run `make test` and `make lint` from the repository root. Worker and transcription tests use a fake transcriber and highlight tests a mocked LLM; neither Whisper nor the Claude API runs in the test suite. Tests cover the existing and social routes, source and rendered video range streaming, render storage and cleanup, restart persistence, multi-instance access, concurrency, transaction rollback, foreign keys, idempotency, usage, and PostgreSQL DDL compilation. `make test-frontend` also runs an isolated live HTTP integration test.

## Clipper Mode (campaigns)

For paid clipping campaigns (Content Rewards / Whop, Vyro, Clipping.net). Built so far: campaigns, brief drafts, compliance, fingerprints, accounts and the posting gate. Submissions, views and earnings come next.

- **Campaigns** (`/v1/campaigns`) store the brief's rules: CPM, max payout per clip, minimum views, allowed platforms, required caption text, #hashtags, @mentions and links, the disclosure (text, caption and/or on screen, how many seconds), banned styles, clip length, pre-approval, posts per clip per account, status and notes.
- **Brief drafts.** `POST /v1/campaign-briefs` sends the pasted brief to `CAMPAIGN_MODEL` (default `claude-opus-5-5`; `openai:<model>` also works) as quoted data and returns a draft with the fields it `found`, the ones `missing`, and notes on anything ambiguous or invalid. It never saves: the creator reviews the form and saves with `POST /v1/campaigns`. Each draft uses one monthly AI action.
- **Footage** is uploaded videos only (`POST /v1/campaigns/{id}/sources`). A video is footage for one campaign, and every clip cut from it is checked against that campaign.
- **Compliance.** `POST /v1/campaigns/{id}/check` returns each rule as pass, fail or manual with the reason. Before render (a project and clip): source, length, and the on-screen disclosure setting. Before posting (a render, platform and caption): also 9:16, allowed platform, required caption elements, caption disclosure, the burned-in disclosure covering the first seconds, and an active campaign; banned styles and pre-approval are manual reminders. Rendering campaign footage that would break the brief returns `422 COMPLIANCE_FAILED`. `burnDisclosure: true` on a render adds the disclosure as a boxed caption at the top for the first seconds, and the render records `{text, start, end}`.
- **Fingerprints.** Every render stores its source range and one 64-bit perceptual hash (dHash of a 9×8 grayscale frame) per second, in `clip_fingerprints`, kept after the file expires. Two clips are near-identical when their source ranges overlap by at least 80% of the shorter clip, or their hashes match (Hamming distance ≤ 10) on at least 90% of the shorter clip's seconds at some offset within ±2 s (`app/campaigns/fingerprint.py`).
- **Accounts.** `POST /v1/campaigns/{id}/accounts` maps a connected account (posts through the API) or a handle you post from by hand. Several accounts can be connected per platform (Social Accounts → *Connect another*; `PATCH /v1/social-accounts/{platform}/{accountId}` sets a label, `DELETE /v1/social-accounts/{platform}?accountId=` disconnects one). Auto-post settings can name the account per platform; otherwise the oldest is used.
- **The posting gate** (`app/campaigns/gate.py`) runs for API publishing (now, scheduled, and the auto-post hand-off) and for manual posts. For campaign footage it requires every brief rule, a mapped account, no near-identical clip posted for another campaign, and fewer posts of this clip (or a near-identical one, e.g. a re-render) on that account than the repost limit. Failed or canceled API posts don't count. A failure returns `422 COMPLIANCE_FAILED` naming each broken rule; nothing is queued.
- **Manual posting** (for platforms where API posting isn't approved yet): `POST /v1/campaigns/{id}/manual-export` returns the MP4 link and a caption made from the saved copy plus every required element it lacks (disclosure first), with its check. After posting, `POST /v1/campaigns/{id}/posts` logs the live URL (checked against the platform's post URL format, never logged twice) after the same gate. `GET /v1/campaigns/{id}/posts` lists API and manual posts.
- **No fake engagement.** The app only publishes your clips and reads their status: no liking, following, commenting, reposting or view buying. `tests/test_no_engagement.py` fails if an adapter gains another method, a scope beyond the reviewed list, or any such endpoint or wording appears in the code.
- Deleting a project removes it from its campaign; deleting the account deletes the campaigns, accounts, posts and fingerprints.

## Clip Factory

A batch pipeline for clipping-campaign work, built on Clipper Mode. Run `make factory` (with `PROCESSING_MODE=local`) in the evening: it scans watched folders, transcribes and mines new footage, renders variants and checks them, tracks scheduled posts and pulls views, pass after pass, until 07:00 (`make factory UNTIL=06:30`, or `UNTIL=` to run nonstop). Then it prints the morning summary: clips ready for review, spend against the caps, open alerts and the to-do list. All six phases are built: intake and batch generation, automatic QA, the review queue, scheduling and submission, the learning loop, and ops. `python -m app.factory --digest` prints today's to-do list (for a morning cron or notification).

- **Watched folders** (`/v1/factory/folders`): a local folder under `WATCH_FOLDER_ROOT` (default `~/ClipFactory`; never inside `MEDIA_DIR`), or an S3/DigitalOcean Spaces bucket and prefix (needs `boto3` — `uv sync --extra kms` — and the usual `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`). New MP4, MOV and WebM files are identified by SHA-256, so a file is imported once however it's renamed or copied; S3 objects already seen (key + ETag) aren't downloaded again. Each import goes through the same ffprobe check as uploads, uses processing minutes, becomes the campaign's footage and is queued. One source processes at a time per creator; the rest wait.
- **Transcribe once.** Transcripts are cached by file content (the existing transcription cache), so a source is never transcribed twice.
- **Moment mining** replaces the normal highlight pass for factory footage. `MINING_MODEL` (default `claude-haiku-5-5`) proposes `FACTORY_CANDIDATES` (15–30, default 20) candidates with hook, clarity and campaign-fit scores and on-screen hook lines; they are snapped to whole sentences inside the campaign's length bounds; length fit is computed. Only the top `FACTORY_ESCALATE_TOP` (default 5) are rescored by `MINING_ESCALATION_MODEL` (default `claude-opus-5-5`). Score = 35% hook + 25% clarity + 25% campaign fit + 15% length fit. Moments are stored with scores, reasons and tier, and also as the project's suggestions. Token use is recorded per creator and as cost.
- **Variants.** The top `FACTORY_RENDER_TOP` (default 6) moments per source are approved for rendering automatically; more can be approved (`POST /v1/factory/moments/{id}/approve`). Each gets `FACTORY_VARIANTS` (default 3) variants that differ in on-screen hook line, caption style, length and opening. They cut the same stretch of footage, so fingerprinting treats them as one clip: you pick one in review, and only one can be scheduled. They are alternatives, not copies to post separately.
- **Render pool.** `RENDER_CONCURRENCY` (default 2) workers claim variants one at a time (leased, retried once), refuse any that would break the brief, render with the hook line, captions and any required disclosure burned in, and save a normal render with its fingerprint. `RENDER_BACKEND=local` runs FFmpeg here; `RENDER_BACKEND=hf` runs the identical FFmpeg command on Hugging Face Jobs (`uv sync --extra hf`, `HF_TOKEN`, `HF_JOB_FLAVOR` default `cpu-upgrade`, `HF_JOB_IMAGE` default `jrottenberg/ffmpeg:6.1-ubuntu`, `HF_JOB_PRICE_PER_HOUR` for cost, default $0.03 — the listed `cpu-upgrade` price). It uploads only the needed stretch of footage through a job volume and syncs the result back. The HF backend is tested with a stand-in client against the installed `huggingface_hub` API; it has not been run on the live service. Render time and cost are stored per variant and in `factory_costs`.
- **Automatic QA** (`app/factory/qa.py`) checks every rendered variant and records each result in `qa_results` (`GET /v1/factory/variants/{id}/qa`):
  - *brief*: the campaign's render rules (footage, length, 9:16, on-screen disclosure);
  - *duplicate*: not near-identical to footage of another campaign, posted or not;
  - *disclosure_ocr*: Tesseract (`brew install tesseract`) must read the disclosure on at least 2 of 3 frames in its window; without Tesseract the render's burned-in record is checked and the result says OCR was unavailable;
  - *legibility*: caption size (≥ 60 px), text/outline contrast (WCAG 4.5:1), and the disclosure band, hook line and captions inside the platforms' shared safe zone (`captions/presets.SAFE_ZONE`) without overlapping. The disclosure now sits 250 px and the hook 400 px from the top, below the apps' top bar;
  - *loudness*: −14 LUFS ±1 and true peak ≤ −1 dBTP, fixed in place with two-pass `loudnorm` (video copied, so the fingerprint is unchanged);
  - *black_silence*: no black opening, ≤ 1 s of black and ≤ 2 s of silence.

  A disclosure or legibility failure is re-rendered once automatically (legibility with the default caption style; the failed render and its fingerprint are deleted). Any other failure, or a second one, discards the variant with its reasons. Passed variants go on to review.
- **Review queue** (`GET /v1/factory/review?campaignId=`): moments with at least one QA-passed cut, best score first, with signed video links and today's pace (decisions, median seconds per clip). `POST /v1/factory/review/{momentId}` approves one cut (`variantId`; the other cuts become `not_chosen`, so only one cut of a moment can be scheduled) or rejects the moment with a quick `reason` (`weak_hook`, `unclear`, `off_brief`, `bad_cut`, `audio`, `visual`, `boring`, `other`). Deciding again replaces the earlier decision. `POST /v1/factory/variants/{id}/edit` changes a cut's hook line or caption style; it is re-rendered, QA'd again, and the moment returns to the queue. Every decision is kept in `review_decisions` with the time the clip was on screen, for the learning loop.
- **Posting limits are mandatory.** Every account mapped to a campaign (a connected account, or a platform + handle posted from by hand) needs a daily cap (1–25), a minimum spacing (≥ 15 minutes) and a posting window in its time zone, set with `PUT /v1/factory/accounts/limits` (`GET /v1/factory/accounts` lists accounts, their limits and suggested values: 3 a day, 3 hours apart, 08:00–22:00). Nothing is scheduled on an account without them. Limits are per account across all campaigns, and count Clipper Mode posts made outside the factory too.
- **Scheduling** (`POST /v1/factory/schedule/plan {horizonDays}`): each approved cut not yet scheduled goes to an account the brief allows, at the earliest time inside its window that keeps its daily cap and spacing. Campaigns whose budget is running low get first pick; a used-up budget, a paused campaign, or no mapped account skips the cut with the reason. Each slot passes the Clipper Mode posting gate (brief, mapped account, no near-identical clip in another campaign, repost limit) before it is created. Captions are built per platform from the hook line and the brief's required text, mentions, links, hashtags and caption disclosure (X is refused if they don't fit 280 characters).
- **API or manual.** A slot is posted through the platform API (a scheduled publish job, which re-runs the gate) only where the app posts publicly: YouTube once `YOUTUBE_PUBLISHING_VERIFIED`, TikTok once `TIKTOK_PUBLISHING_AUDITED` and with TikTok consent saved in posting settings, X and Instagram — and never for pre-approval campaigns. Otherwise it is a **manual bundle** (`GET /v1/factory/slots/{id}/bundle`: MP4 link, the exact caption and a checklist); paste the live link back with `POST /v1/factory/slots/{id}/live`, which logs it through the same gate. `make factory` marks API slots posted or failed as their jobs finish.
- **Submissions.** Every live post becomes a submission "ready" to submit to its campaign (`GET /v1/factory/schedule` lists them with the campaign link); `PATCH /v1/factory/submissions/{id}` marks it submitted, then approved, rejected (with reason) or appealed, with the payout. Submitting on Content Rewards, Vyro or Clipping.net stays a manual step.
- **Budgets.** `PUT /v1/factory/campaigns/{id}/budget {remainingUsd, alertBelowUsd}`; campaigns at or under their warning level are flagged (and scheduled first), used-up ones aren't scheduled. `GET /v1/factory/digest` (and `--digest`) lists manual posts due in 24 hours, posts to submit, budget alerts and approved clips still waiting.
- **Views.** `make factory` reads views of live posts from connected accounts through official read APIs, every 6 hours for 30 days: YouTube views with the existing `youtube.readonly` permission; YouTube average view percentage with `METRICS_YOUTUBE_RETENTION=true` (adds `yt-analytics.readonly`); TikTok with `METRICS_TIKTOK=true` (adds `video.list`); Instagram with `METRICS_INSTAGRAM=true` (adds `instagram_business_manage_insights`); X with `METRICS_X=true` (paid API reads). Turning a flag on means reconnecting that account to grant the new read-only permission. Posts made from a handle that isn't connected, or anything else, take typed-in views: `POST /v1/factory/submissions/{id}/views {views}`.
- **Earnings and time.** Estimated earnings are $0 below the campaign's minimum views, otherwise views ÷ 1000 × CPM, capped per clip; an entered payout replaces the estimate. `POST /v1/factory/timer/start {campaignId}` / `POST /v1/factory/timer/stop` track time per campaign (one timer at a time).
- **Report** (`GET /v1/factory/report?days=7`, the Report screen): earnings per hour per campaign, review and submission approval rates, rejection reasons, and average views by hook type, length, caption style, platform and posting time, with each one's lift over your average.
- **Learning.** Traits with at least 3 posts with views feed back: hook types and lengths that over- or under-perform become prompt guidance for moment mining (with your most common rejection reasons) and a score bonus of at most ±1 point out of 10; caption styles are tried in order of results. `PUT /v1/factory/preferences {minEarningsPerHour}` sets your threshold: a campaign with at least 2 tracked hours in the last 30 days earning less than that per hour is scheduled after the others and gets half as many moments rendered automatically.
- **Cost guard.** Daily caps per creator (UTC day): `FACTORY_DAILY_AI_USD` for mining and `FACTORY_DAILY_GPU_USD` for paid renders (both default $5), overridable per creator with `PUT /v1/factory/ops/caps {dailyAiUsd, dailyGpuUsd}`. When today's spend reaches a cap the breaker opens: new footage waits (AI) and paid renders aren't started (GPU; local renders are free and never held) until the next UTC day or a higher cap. Work already running finishes, so a cap can be passed by at most one source's mining or the renders in flight. Five render failures in a row pause renders for 30 minutes (`POST /v1/factory/ops/resume-renders` resumes early).
- **Alerts.** With `SENTRY_DSN` set, the API, worker and factory report unhandled errors, mining failures, renders out of retries, render pauses, budget trips (once per day) and crashed factory passes to Sentry, with ids only (no personal data, request bodies off). Without it they are logged. A crashed pass never stops the overnight run.
- **Ops dashboard** (`GET /v1/factory/ops`, the Ops screen): clips in each stage from footage to paid, today's spend against the caps and the last 7 days, estimated vs paid earnings for 30 days (and what paid posts earned against their estimate), the factory process's heartbeat, and alerts.
- `GET /v1/factory` shows folders, footage, clips per stage (including QA passed/discarded) and today's spend; `GET /v1/factory/projects/{id}/moments` lists moments with their variants and QA status.
- **Hard rules** in tests: no browser automation, anti-detect, proxy or account-farm code (`tests/test_no_engagement.py`), plus the Clipper Mode posting gate.

## Smart Edit

Automatic multi-shot edits of a clip, described by a versioned **edit decision list** (EDL, `app/smartedit/edl.py`) instead of changes to the video. All 6 phases are built: word timing, speaker labels, cut candidates and the EDL core; multi-shot edits, the renderer and the Smart Edit screen; B-roll and product visuals; animated subtitles; the full renderer with the Clip Factory stage; and cost and quality guards.

**Try it on any video** (no database or web app needed):

```bash
make smart-edit SOURCE=~/Movies/podcast.mp4 START=12 END=45            # -> smart-edit.mp4 (1080x1920)
make smart-edit SOURCE=talk.mp4 START=0 END=30 OUT=short.mp4 STYLE=two-tone ARGS="--ai --emoji --aggressiveness high"
```

It transcribes the range, aligns words, labels speakers, tracks faces, drafts the edit (rules, or `--ai`), plans shots, renders with animated subtitles at −14 LUFS, and prints a JSON summary with the quality checks. It exits with status 2 if a check fails. B-roll needs the app. Install with `uv sync --extra smartedit` (included in `make install` / `make run`). Open it from a clip's preview: **Smart Edit**.

- **Start one:** `POST /v1/projects/{id}/clips/{clipId}/smart-edits {draft: ai|rules, aggressiveness: off|light|medium|high, platform: any|shorts|tiktok|reels, splitScreen, shotSeconds}` (`GET` on the same path lists the clip's edits). The processing worker then:
  1. re-aligns only that clip's words with WhisperX (`SMARTEDIT_ALIGN=whisperx`, the default) and records each word's confidence. Without WhisperX the transcript's timing is used and marked approximate;
  2. labels speakers (`SMARTEDIT_DIARIZE=true`) with SpeechBrain's ECAPA speaker model and clustering. The model is downloaded once and needs no account or token. pyannote (WhisperX's own diarizer) isn't used because the WhisperX release that installs here needs pyannote 3.x, which fails with this torch/torchaudio;
  3. finds cut candidates: silences, fillers ("um", "uh", plus "like" and "you know" only when used as fillers) and false starts (a repeated phrase or a cut-off word);
  4. tracks faces with OpenCV's YuNet detector (a 230 KB MIT-licensed model, downloaded once to `~/.cache/ai-shorts-generator/models` or `SMARTEDIT_MODELS_DIR` and checked against a pinned SHA-256). OpenCV 5 dropped the old Haar detector, so without YuNet, framing stays centred;
  5. drafts the EDL. **AI draft** (`draft: ai`, the default, one AI action): `SMARTEDIT_MODEL` (default `claude-haiku-5-5`) answers in word ids, never raw times. It chooses an optional hook from later in the clip (at most 3 s, moved to the front: montage mode), the stretches to keep and up to 8 emphasis words. Jump cuts are applied inside the kept stretches and the EDL is validated. Problems go back for one retry, then `SMARTEDIT_ESCALATION_MODEL` (default `claude-sonnet-5-5`) gets one try, and after that the rule-based draft is used, with the reason recorded. **Rules** (`draft: rules`, free): jump cuts only. If either makes the clip shorter than the brief allows, a gentler level is used. Token use is recorded per creator;
  6. plans shots:
     - framing follows the speaker's face, ignoring small moves (a dead zone);
     - punch-ins from 100% to 115% alternate on emphasis words, at jump cuts, and whenever a shot runs past 1.5× the pacing target (average shot length: Shorts 2.6 s, Reels 2.3 s, TikTok 2 s, or `shotSeconds`);
     - with two diarized speakers on camera, the shot follows whoever is talking. Each speaker is matched to the face whose mouth moves most while they speak; with no clear evidence, left to right;
     - quick back-and-forth (turns under 1.5 s for at least 2.5 s) becomes a split screen, one speaker above the other (`splitScreen`).

     A brief that bans edits gets no cuts and no zooms.

  Timings are cached by source, range and transcript revision (`MEDIA_DIR/smartedit-cache/`).
- **The EDL** has these parts:
  - `segments` (source in/out, played in list order);
  - `shots` (framing and zoom per segment);
  - `overlays` (asset, output time, style, position, transition);
  - `subtitles` (style, emphasis, emoji);
  - `audio` (fades at cuts, music, target loudness);
  - `meta`.

  Words stay in source time. The cut map (`CutMap`) converts them to output time, so subtitles stay right after any re-cut.
- **Validation** runs on every draft and save.
  - It fixes small problems and records what it changed: cuts through a word snap to its edge, dead air before the first word is trimmed, framing stays inside the frame, and overlays whose asset is gone are dropped.
  - It rejects structural ones:
    - footage outside the source, or used twice;
    - segments out of order (unless `meta.montage`, which must open with a hook of at most 3 s);
    - a length outside the brief;
    - unknown segments or speakers;
    - overlays without a recorded licence, or clashing with each other;
    - unknown subtitle styles or music;
    - anything the campaign bans.
- **Campaign rules:** campaigns now have `allow_broll`, `allow_stock`, `allow_ai_images`, `allow_edits` and `allow_music`. Each is true unless the brief bans it, and brief extraction sets them. A ban blocks any EDL containing that element.
- **B-roll and product visuals** (`app/smartedit/broll.py`, `sources.py`, `relevance.py`). With an AI draft and `broll: true` (the default; part of the same AI action):
  1. `SMARTEDIT_MODEL` picks up to `SMARTEDIT_MAX_OVERLAYS` (default 4) moments worth illustrating: products, places, numbers, claims, things. Answers are in word ids, the opening second is skipped, and overlays are at least 0.8 s apart. Each moment gets a stock query (objects, places and actions only: never names, faces, brands or logos), an image prompt and a style: full-screen cutaway (the speaker keeps talking), picture-in-picture, product card (a campaign asset with its label) or stat callout (a big number or short claim).
  2. Sources are tried in order, skipping any the brief bans:
     1. the campaign's own assets, matched by name (upload them on the campaign page or with `POST /v1/campaigns/{id}/assets?label=…`: JPEG, PNG or WebP images, or MP4, MOV or WebM videos up to 120 s and 200 MB). A campaign's assets are only ever used in its own clips;
     2. Pexels (`PEXELS_API_KEY`), then Pixabay (`PIXABAY_API_KEY`), through their official search APIs;
     3. AI images: `SMARTEDIT_IMAGE_PROVIDER=flux` (local, about 50 s an image on Apple silicon), `hf` (Hugging Face Inference, `HF_IMAGE_MODEL`, needs `HF_TOKEN`), `openai`, or `none`. Stills get a slow Ken Burns move.
  3. Each source's candidates are scored by the vision relevance check (`SMARTEDIT_VISION_MODEL`, default `claude-haiku-5-5`, sent small thumbnails only): 0–10 fit against what is said. Below `SMARTEDIT_RELEVANCE_MIN` (default 6) the next source is tried. In a campaign clip, stock or AI images showing a recognisable person, logo or brand are refused, because the stock licences forbid implying endorsement or commercial use of brands. Unscored stock or AI images are never used; campaign assets need no score. With nothing fitting, the moment is skipped and the reason kept.
  4. Only the chosen file is downloaded (size-capped). Every asset is stored once per creator by SHA-256 (`MEDIA_DIR/smartedit-assets/`) with its source, page link, author, licence, licence link and attribution. Assets can't be stored without a licence, and the validator rejects overlays of an asset without one. `GET /v1/smart-edit-assets` lists the library, with signed thumbnail links.
  5. Stat callouts and product cards are drawn as transparent PNG cards (Montserrat).

  **Stock API rules** (read December 2026; enforced in `sources.py`):
  - Pexels: 200 requests an hour and 20,000 a month (the app stays under 190 an hour, per process); show a prominent link to Pexels and credit photographers where possible.
  - Pixabay: 100 requests a minute (the app stays under 90); search results are cached for 24 hours (`MEDIA_DIR/smartedit-cache/search/`); images are downloaded, never hotlinked; no mass downloads.
  - Either source answering HTTP 429 is paused for its `Retry-After`, and the next source is tried.
  - The editor shows "Photos and videos provided by Pexels" / "from Pixabay" links and each asset's credit. Neither licence requires credit in the published video; the screen offers the credits to paste into a caption.
  - Pexels' API terms page was unreachable, so its caching rules are unverified.
  - Never scrapes Google, YouTube or social platforms.
- **Animated subtitles** (`app/smartedit/subtitles.py`, `layout.py`, `styles.py`):
  - **Timing:** subtitles are written as ASS from the aligned word times, retimed through the cut map, with one event per word starting at that word's time. A render test measures each word lighting up 3–30 ms after its aligned time (it must be within ±50 ms; one frame at 30 fps is 33 ms).
  - **Layout:** 1–3 words per line (`subtitles.words_per_line`, capped by the style), with word-by-word highlight, or "fill" (everything said so far).
  - **Motion:** the spoken word can pop (grow in over `pop_ms`), and lines can scale in or fade in.
  - **Emphasis and emoji:** emphasis words (from the AI draft, or kept or removed on the screen) get the style's emphasis colour and size. The AI draft can also suggest up to 3 emoji for key words. They're only shown when `emoji_enabled` is on (off by default), in the bundled monochrome Noto Emoji font (OFL, `app/captions/fonts/NotoEmoji-Bold.ttf`; only its full Unicode character maps are kept, so libass finds the emoji).
  - **Styles are JSON** (`app/smartedit/subtitle_presets/*.json`):
    - Clean Bold, Creator Pop and Minimal Highlight have the same ids as the editor's caption presets, so saved edits keep working.
    - The new ones are Bold Karaoke, Minimal, Boxed (an opaque box behind each line), Outline Pop and Two-Tone Highlight.
    - Add your own as JSON files in `SUBTITLE_PRESETS_DIR` (same fields; a file with a built-in id replaces it). Each file is checked when loaded: one that doesn't parse, or names a font that isn't bundled, is skipped with a log line.
    - `GET /v1/smart-edit-subtitle-styles` lists them.
    - The normal editor's caption presets and the Clip Factory's variants are unchanged.
  - **Safe zones:** text stays inside the platform's safe zone (approximate values for Shorts, TikTok and Reels; "any" uses the union). With placement `auto`, each line tries its style's height, then high, then the middle, and takes the first clear of faces (face tracking mapped through each shot's crop, split screens included) and inset overlays (picture-in-picture and cards) showing at the same time. `low`, `middle` and `high` pin it.
  - **Screen:** the Smart Edit screen's **Subtitles** panel sets the style, words per line, position, emoji and emphasis.
- **Rendering:** `POST /v1/smart-edits/{id}/render {quality: preview|final}` compiles the current version into one FFmpeg pass (`app/smartedit/compile.py`):
  - each segment is its own fast-seeked input, so a montage never decodes the footage in between;
  - video is cut on exact frame numbers from the cut map, so picture and sound stay in sync however many cuts there are;
  - shots are crops (a zoom is a smaller crop window, a split screen is two stacked 9:8 crops), and a "smooth" shot pans over 0.4 s;
  - every cut gets an 8 ms audio fade (no pops), and subtitles retimed through the cut map are burned in;
  - sound: a quick audio-only pass measures the speech, then the single full pass applies the gain with a peak limiter. The result is −14 LUFS with peaks under −1.5 dBFS, the approach Story Mode's voiceovers use; tests measure each render at −14 ±1 LUFS and true peak ≤ −1 dBTP. An optional music bed (`audio.music`: a track from the music library, `STORY_MUSIC_DIR`) is set `under_voice_db` (default 18) below the measured speech and swells after the last word, using Story Mode's ducking;
  - the render cache: each render's inputs are hashed (the EDL, the words, the quality, every asset's SHA-256, the subtitle style, the source, disclosure, hook and faces). Rendering an unchanged edit again reuses the previous file instantly, for previews and finals alike (no duplicate render record). Each render's time and cost (local: $0) are kept and shown;
  - overlays are drawn on the finished timeline. Cutaways fill the frame, picture-in-picture is a bordered inset top right that slides in, cards zoom in, and stills get Ken Burns. The speaker's audio carries on underneath.

  The preview is 480×854 (`ultrafast`). It is served from a signed link (`/v1/smart-edit-previews/{id}`), isn't a render, and can't be posted. The final render is 1080×1920 and becomes a normal render: it is checked against the campaign brief first (render compliance plus the EDL's campaign rules) and fingerprinted with every source stretch it uses (`clip_fingerprints.source_ranges`). Duplicate detection compares the total overlapping footage, so two edits of the same moment still count as the same clip for the one-campaign rule. Deleting the project removes its Smart Edits and previews.
- **Clip Factory stage:** turn on "make this campaign's variants with Smart Edit" (`smart_edit`, off by default) on a campaign.
  - Each approved moment's variants are then Smart Edits, running between mining and Auto-QA.
  - The variants differ in cut pacing, shot length, whether B-roll is added, and subtitle style (`app/smartedit/factory.py`), and each keeps its hook line on screen.
  - A variant waits in `editing` until its edit is drafted (`make factory` runs the Smart Edit step in every pass), then the render pool renders its EDL at final quality on this machine. QA checks it as usual, against the render's own length.
  - Fingerprints cover every stretch used.
  - AI drafts count against the factory's daily AI budget, not the monthly AI actions. Once that budget is spent, variants get jump cuts only, with a note.
- **Retention:**
  - Smart Edit previews are deleted after `render_retention_days` (7).
  - A project's Smart Edits (they hold the transcript's words) are deleted with its analysis after `analysis_retention_days` (30).
  - The cached word timings and face tracks go after the same 30 days, and cached stock searches after 24 hours.
- **Golden render test:** `tests/test_smartedit_render.py` renders a fixed EDL (cuts, a punch-in, an inset overlay, karaoke subtitles) and compares perceptual hashes of frames at fixed times with `tests/fixtures/golden_smartedit.json` (within 8 of 64 bits, so encoder noise passes but a moved crop or caption doesn't). After an intended change to the output, rerun it with `UPDATE_GOLDEN=1`.
- **Cost guards:**
  - Drafting uses `SMARTEDIT_MODEL` (cheap) and escalates to `SMARTEDIT_ESCALATION_MODEL` only when a draft fails validation twice.
  - A creator's AI draft (which includes its B-roll plan and relevance checks) counts as one AI action, and every call's tokens are recorded. Factory drafts count against the factory's daily AI budget instead.
  - Daily caps per creator (UTC day): `SMARTEDIT_DAILY_STOCK_CALLS` (default 100) real Pexels/Pixabay requests (cached searches are free), and `SMARTEDIT_DAILY_IMAGES` (default 20) AI images costing at most `SMARTEDIT_DAILY_IMAGE_USD` (default $2; local FLUX costs nothing).
  - At a cap, that source is skipped until tomorrow (B-roll falls back to the next source or is left out), and an ops alert is raised once a day. Today's usage shows on the Ops screen.
- **Quality checks** (`app/smartedit/quality.py`) run on every final Smart Edit render (shown on the Render panel) and in Clip Factory QA for Smart Edit variants, where a failure discards the variant:
  - *black_frames*: no black frame anywhere;
  - *face_cover*: no inset (picture-in-picture or card) over a tracked face for more than 1 s (full cutaways are allowed);
  - *subtitle_contrast*: the text colour against the picture just above and below each caption line in the rendered frames, at least 3:1. A solid box or a thick contrasting outline also passes;
  - *clipping*: no audio samples at full scale.
- **Editing and versions:**
  - `PUT /v1/smart-edits/{id}/edl {edl, baseVersion}` saves a new version (409 if someone saved first). `POST /v1/smart-edits/{id}/check` validates without saving.
  - `GET /v1/smart-edits/{id}/versions` lists versions, and `POST …/versions/{n}/restore` makes an old one current again.
  - `POST /v1/smart-edits/{id}/retry` re-queues a failed edit. `POST /v1/smart-edits/{id}/redraft` drafts a new version with other settings (word timing and faces are cached).
  - The **Sound** panel picks a music bed and how far under the voice it sits. The Render panel says how long a render took, or that an unchanged edit was reused.
  - The screen's **B-roll and visuals** panel lists each overlay with its thumbnail, source and credit. You can switch between cutaway and picture-in-picture, swap in any asset from your library, move or remove an overlay, and see the moments that got no B-roll and why.
  - The **Smart Edit screen** shows the cuts (nudge either edge by 0.1 s, or remove one), the shots (toggle a punch-in), what was adjusted automatically, preview and final rendering, and the versions (restore any). Edits are checked before they're saved as a new version.

## Social publishing

Connect accounts under **Settings → Social Accounts**, then open a rendered Short and choose **Review & publish**. YouTube, TikTok, X and Instagram use separate official API adapters, encrypted user OAuth tokens and independent persistent publishing jobs, posted now or at a scheduled time. Start `make worker` in a second terminal using the same environment, database and media directory as `make run`. Platforms default disabled until configured.

See [social publishing setup](../docs/social-publishing.md) for each platform's developer app (redirect URIs, scopes, environment variables), what each platform's review requires, and security and the [environment template](.env.social.example). The OpenAPI contract includes the new endpoints, including the asynchronous 202 publish response. No live platform credentials or copy-model key are included.
