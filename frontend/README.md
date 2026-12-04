# Shorts Studio frontend

The existing static HTML application uses its React-backed DC runtime, with no build step. API calls and workflow state remain in `AI Shorts Generator.dc.html`; `services.js` provides the HTTP client and mock test service. `support.js` is the existing generated runtime.

Run `make run` and `make frontend` from the repository root in separate terminals. Open http://127.0.0.1:3000. Configure the API origin in `config.js`. Demo credentials and backend feature flags are documented in `../backend/README.md`.

Sign-in is **Continue with Google** (when the backend has Google configured) and/or the email/password form (when `ALLOW_PASSWORD_LOGIN` is on); the login screen asks `/v1/auth/options` which to show. Sessions are httpOnly cookies set by the API, so the page never sees or stores a token: nothing is written to browser storage. The HTTP client sends requests with credentials, keeps the session's CSRF token in memory (from sign-in or `/v1/me`) and sends it as `X-CSRF-Token` on writes, and on a 401 performs one shared `/v1/auth/refresh` and retries. Login survives page refresh through the cookies; logout and authentication errors end the session. A failed Google sign-in returns with `?auth_error=<code>`, which is shown once and removed from the address bar. Serve the frontend and API from the same host (e.g. both `localhost`) so the browser sends the SameSite=Lax cookies.

## Presentation architecture

- `app.css`: centralized light/dark tokens, 8px spacing scale, shared controls, screen layouts, breakpoints, focus states, reduced-motion behavior.
- `components.js`: reusable React presentation components and screen composition. `ShortsUI.App` receives view data and callbacks from the page controller using the runtime's existing `x-import` mechanism.
- Shared components include AppSidebar, PageHeader, ProjectTable, ClipCard, ScoreIndicator, VideoPreview, ProcessingStatus, UploadDropzone, CaptionPresetCard, UsageIndicator, EmptyState, ErrorState, and StatusBadge.
- `industry.css` and the `_ds/` artifacts remain for the existing standalone service diagnostics page.

The main workflow is Dashboard → New Project → Processing → Best moments → Preview → Rendered Short. Projects, Usage, Settings, transcript editing, regeneration, cancellation, retry, and existing downloads remain accessible. Appearance is a browser preference, not an account setting. Mobile navigation collapses below 900px; editing panels stack below 640px.

Best moments shows Claude's highlight candidates with one engagement score (and, with signals enabled, the loudness/scene adjustment). The editor preview shows the chosen framing (center crop by default, or the full source frame) with a live karaoke caption overlay in the selected style; caption text and timing are edited per line and saved before rendering. Clip previews stop at the selected interval. Render quality supports the backend's 1080p and 720p options. Processing shows actual stage changes; uploads use an indeterminate transfer state because the fetch client does not expose reliable byte progress. Project thumbnails use real source playback links, with placeholders when source media is unavailable.

## Backend capability boundaries

The API renders MP4 videos with burned-in karaoke captions in three caption styles, and exports TXT/JSON transcripts plus per-render SRT/ASS subtitle files. Burned-in hook text, watermark rendering and cover downloads are not implemented. Optional platform-specific social copy is now provided by the configured social copy service. Their requested UI surfaces are clearly marked unavailable. Unavailable branding controls sit in a compact disclosure so the primary workflow stays clear. The suggested hook can be copied for publishing; the UI does not fabricate platform-specific metadata or imply that disabled settings affect the exported video.

Source retention is 24 hours; rendered files are retained for 7 days; analysis for 30 days. The upload contract accepts MP4/MOV/WebM, 30 seconds–3 hours, up to 4 GB.

## Verification

`make test-frontend` runs the service contract tests and Node tests, including a real isolated FastAPI integration. No browser dependency is required for those checks. `make test` runs the backend suite, including FFmpeg export verification.

`browser-smoke.cjs` is an optional real Chrome/Playwright test. It checks login restoration after refresh, logout, project search, the absence of a URL import option, file upload, status transitions, transcript corrections, regeneration, video playback, 720p rendering, downloading, themes, responsive layouts, keyboard navigation, project deletion, action placement, and empty/loading/error states. It requires an **isolated** seeded backend (`APP_ENV=test SEED_DEMO_DATA=true ALLOW_PASSWORD_LOGIN=true`) and a 30–60 second test MP4. It creates a test project and deletes it on successful completion; failed runs may leave a test project in that isolated database.

Example (install test tools outside the app):

```sh
npm install --prefix /tmp/shorts-ui-tools playwright
# In a separate terminal, from backend/:
DATABASE_URL=sqlite+pysqlite:////tmp/shorts-ui-test.db \
MEDIA_DIR=/tmp/shorts-ui-media APP_ENV=test SEED_DEMO_DATA=true ALLOW_PASSWORD_LOGIN=true \
uv run --locked uvicorn app.main:app --host 127.0.0.1 --port 8011
# From the repository root, with make frontend running on port 3000:
PLAYWRIGHT_MODULE=/tmp/shorts-ui-tools/node_modules/playwright \
BACKEND_TEST_URL=http://127.0.0.1:8011 \
VIDEO_TEST_FILE=/absolute/path/to/test-video.mp4 \
node frontend/browser-smoke.cjs
```

`CHROME_PATH` overrides the default macOS Chrome executable. `FRONTEND_TEST_URL` and `SCREENSHOT_DIR` can override the frontend URL and screenshot directory. Screenshots and test media should stay outside the repository.

## Story Mode

`story-ui.js` holds the Story screens; the page controller owns their state and API calls (`storyView()` in the `.dc.html`).

1. **Start:** New Project → **Story**. Choose *Write from a topic* or *Paste a story*, then pick a genre, a length (30/45/60 s) and an optional tone. *Write script* waits about 20 s for Claude and opens the story.
2. **Editor:** a light scene editor for fixing what the automation got wrong (no timeline, effects or transitions). Every change saves itself about a second after you stop typing; the *Video* panel says *Saving…*, *All changes saved*, or why a change was refused (with *Try again*). Saves go one at a time with the latest revision; if the story changed elsewhere the save is retried once on the newer version.
   - **Video:** title, hook, the default voice preset (with *Sample*) and visual style preset, the scene count and total length, the word budget with timing warnings, *Shorten script* and *Write a new script*.
   - **Scene list** (left): a thumbnail, the narration's start, words and seconds, and badges for an out-of-date voice, a queued or failed preview. Drag a scene, use its ↑/↓ buttons, or press Alt+↑/↓ on it to reorder.
   - **Scene** (right): narration (the captions come from it) with words and seconds; *What we see* and mood for AI pictures; the picture with its source and licence, *Upload image* (licence, credit, link and a required rights confirmation) and *Choose from library*; trim start and end, with the kept words shown and cut words struck through; a voice and a visual style for this scene (*Video default* or a preset) with *Sample*; *Include in video*, *Undo (n)*, *Duplicate* and *Delete*; *Regenerate scene* and *Preview scene*, whose 540×960 clip plays in place.
   - **Background, music & render:** the background for scenes without their own image (AI pictures, generated loops, your folder's loops, your uploads), music, caption style (used by the *Classic* style), captions on or off and the title card. *Preview all* joins quick previews of every scene. *Render final* (or *Voice n scenes and render* when some need speaking) shows progress, then the final preview, *Download MP4* and *Review & publish*. From publishing, *Back to your story* returns here.
   - Editing is locked only while a voice or the final render runs; previews never lock it.
3. **Stories:** listed in the sidebar with their status.

While a voice, render or preview runs, the page polls the story every 1.5 s, stops when you leave the page, and shows the server's readable error if the job fails. The mock backend answers story calls with `STORY_UNAVAILABLE`, because Story Mode needs the real script writer, voices and FFmpeg.

## Clipper Mode

`campaign-ui.js` holds the Campaigns screens; the page controller owns their state and API calls. **Campaigns** (sidebar) lists campaigns. **New campaign** takes a pasted brief, *Draft rules from brief* fills the form and marks each field "from brief" or "not in brief", and nothing is saved until *Save campaign*. A campaign page shows its rules, its source footage (add or remove uploaded videos) and *Check renders before posting*: choose a platform, paste the caption, and every rule is listed with what to fix. In the clip editor, campaign footage shows the campaign, a *Burn in disclosure* toggle when the brief needs it on screen, and the pre-render check. The campaign page also maps **accounts** (connected ones, or a handle you post from by hand), and each render has a posting card: choose the account, *Check against brief*, or *Prepare manual post* for the MP4 and a completed caption, then paste the live link and *Log post*. **Posts** lists API and manual posts. Social Accounts shows every connected account per platform with a label and its own Disconnect, and Review & publish asks which account to use when a platform has several.

## Clip Factory

`factory-ui.js` holds the **Clip Factory** screen (sidebar): clips per pipeline stage and today's spend (filterable by campaign), watched folders per campaign (a local folder under the watch root, or an S3/Spaces bucket and prefix), *Scan folders now*, imported footage with its status, and each source's mined moments with scores, reasons, variant render status and QA result (passed, or discarded with the reasons). *Approve for render* queues variants of a candidate moment.

`review-ui.js` holds **Review** (sidebar), a keyboard-first queue: the clip autoplays on a loop (muted until **M**), ranked by score and filterable by campaign. **A** approves the cut on screen, **R** then **1–8** rejects with a reason, **E** edits the hook line or caption style (re-rendered and checked again), **V** switches cut, **J/K** next and previous (decided cards stay, and can be decided again). The next three clips preload. The header shows today's decisions, median seconds per clip and what's left. Shortcuts are ignored while typing in a field.

`schedule-ui.js` holds **Schedule** (sidebar): campaign budgets and alerts; *Schedule* approved clips over the next 1–14 days with the reasons anything was skipped; manual posts due in 24 hours, each with a bundle (download, exact caption with *Copy*, checklist, live-link field and *Log post*); posts ready to submit (copy link, open the campaign, *Mark submitted*); upcoming posts with *Cancel*; posting limits per account (prefilled with suggestions, but nothing is scheduled until they are saved); and today's digest.

## Social publishing

`social-ui.js` contains Social Accounts, the review/editor screen and shared publishing history. The page controller and HTTP client handle OAuth popup validation, cached/edited copy, explicit approval, real batch polling and failed-only retries. Settings → Social Accounts manages connections; rendered Shorts link to **Review & publish**. Native YouTube, TikTok, X and Instagram drafts are separate, and posts can be published now or scheduled. No platform is selected automatically. TikTok settings come from live creator info, with no initial privacy choice and separate required consent. AI generation asks the creator to confirm the saved transcript first.

**Posting queue** (sidebar) holds daily posting times and per-platform settings. Creators tick rendered Shorts and approve them once; each takes the next free time, gets AI-written captions, and is handed to publishing 15 minutes before its slot. The page refreshes every 20 s while open. See [auto-posting](../docs/social-publishing.md#auto-posting-queue).

Configure platform credentials/flags, a copy model and the worker as described in [social publishing setup](../docs/social-publishing.md). `social-browser-smoke.cjs` adds mocked provider publishing checks to the optional browser regression; no external content is posted. `http-client.test.cjs` covers the Story controller flow against a fake API and a live isolated backend (`STORY_MODEL=demo`, `STORY_TTS_PROVIDER=demo`), and checks that every client endpoint exists in `openapi.yaml`.
