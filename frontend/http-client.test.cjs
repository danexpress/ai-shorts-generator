const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const vm = require('node:vm');
const { spawn, spawnSync } = require('node:child_process');
const S = require('./services.js');

const response = (data, status = 200) => ({ ok: status < 400, status, text: async () => JSON.stringify(data) });
const session = { user: { displayName: 'Maya', email: 'maya@example.com' }, usage: { usedMinutes: 19, limitMinutes: 60, remainingMinutes: 41 }, features: {}, activeJob: null };

function memoryStorage() {
  const items = new Map();
  return {
    items,
    getItem: key => items.get(key) ?? null,
    setItem: (key, value) => items.set(key, String(value)),
    removeItem: key => items.delete(key),
  };
}

// Cookie sessions: the browser holds httpOnly cookies; the client keeps only the
// session's CSRF token in memory and never writes to browser storage.
const signedIn = { ...session, csrfToken: 'csrf-1', access_token: 'api-token', expires_in: 3600 };

function recorder(routes = {}) {
  const calls = [];
  const fetch = async (url, init) => {
    calls.push({ url, ...init });
    const path = new URL(url, 'http://api.test').pathname;
    const route = routes[path];
    if (route) return typeof route === 'function' ? route(init, calls) : route;
    if (path === '/v1/auth/google') return response(signedIn);
    return response(session);
  };
  return { calls, fetch };
}

test('requests carry cookies, never a stored token, and nothing touches browser storage', async () => {
  const storage = memoryStorage();
  const { calls, fetch } = recorder();
  const api = S.createHttpApi({ baseUrl: 'http://api.test/', fetch, storage });
  await api.signIn({ email: 'maya@example.com', password: 'secret' });
  await api.me();
  assert.equal(storage.items.size, 0);
  for (const call of calls) {
    assert.equal(call.credentials, 'include');
    assert.equal(call.headers.Authorization, undefined);
  }
  assert.deepEqual(JSON.parse(calls[0].body), { email: 'maya@example.com', password: 'secret' });
});

test('the CSRF token from sign-in or /me is sent on writes only', async () => {
  const { calls, fetch } = recorder({ '/v1/me': response({ ...session, csrfToken: 'csrf-from-me' }) });
  const api = S.createHttpApi({ baseUrl: 'http://api.test', fetch });
  await api.signIn({ email: 'maya@example.com', password: 'secret' });
  await api.processProject('prj 1', { goal: 'viral' }, { idempotencyKey: 'one' });
  assert.equal(calls[1].url, 'http://api.test/v1/projects/prj%201/process');
  assert.equal(calls[1].headers['X-CSRF-Token'], 'csrf-1');
  assert.equal(calls[1].headers['Idempotency-Key'], 'one');
  // After a page reload the token comes from /v1/me.
  const reloaded = S.createHttpApi({ baseUrl: 'http://api.test', fetch });
  await reloaded.me();
  assert.equal(calls.at(-1).headers['X-CSRF-Token'], undefined);
  await reloaded.getProjectPlayback('project-1');
  assert.equal(calls.at(-1).method, 'POST');
  assert.equal(calls.at(-1).headers['X-CSRF-Token'], 'csrf-from-me');
});

test('uploads send raw video bytes with their content type', async () => {
  const { calls, fetch } = recorder();
  const api = S.createHttpApi({ baseUrl: 'http://api.test/', fetch });
  await api.signIn({ email: 'maya@example.com', password: 'secret' });
  const file = new Blob(['video-bytes'], { type: 'video/mp4' });
  await api.uploadMedia('upload-1', file);
  assert.equal(calls[1].url, 'http://api.test/v1/uploads/upload-1/media');
  assert.equal(calls[1].headers['Content-Type'], 'video/mp4');
  assert.equal(calls[1].body, file);
});

test('an expired session refreshes once, shared by concurrent requests, then retries', async () => {
  let expired = true;
  const { calls, fetch } = recorder({
    '/v1/projects': () => (expired ? response({ error: { code: 'UNAUTHENTICATED' } }, 401) : response([])),
    '/v1/auth/refresh': () => { expired = false; return response({ csrfToken: 'csrf-2', expiresIn: 900 }); },
  });
  const api = S.createHttpApi({ fetch });
  const [a, b] = await Promise.all([api.listProjects(), api.listProjects()]);
  assert.deepEqual([a, b], [[], []]);
  assert.equal(calls.filter((c) => c.url.endsWith('/v1/auth/refresh')).length, 1);
  await api.createUpload({});
  assert.equal(calls.at(-1).headers['X-CSRF-Token'], 'csrf-2');
});

test('a refresh racing another tab retries the request instead of signing out', async () => {
  let attempts = 0;
  const { fetch } = recorder({
    '/v1/me': () => (++attempts === 1 ? response({ error: { code: 'UNAUTHENTICATED' } }, 401) : response(session)),
    '/v1/auth/refresh': response({ error: { code: 'REFRESH_IN_PROGRESS' } }, 409),
  });
  assert.equal((await S.createHttpApi({ fetch }).me()).user.email, session.user.email);
});

test('a failed refresh ends the session and reports UNAUTHENTICATED', async () => {
  const { calls, fetch } = recorder({
    '/v1/me': response({ error: { code: 'UNAUTHENTICATED' } }, 401),
    '/v1/auth/refresh': response({ error: { code: 'UNAUTHENTICATED' } }, 401),
  });
  const api = S.createHttpApi({ fetch });
  await assert.rejects(api.me(), { code: 'UNAUTHENTICATED' });
  assert.equal(calls.filter((c) => c.url.endsWith('/v1/me')).length, 1);  // no retry loop
});

test('session endpoints never trigger an automatic refresh', async () => {
  const { calls, fetch } = recorder({ '/v1/auth/google': response({ error: { code: 'UNAUTHENTICATED' } }, 401) });
  await assert.rejects(S.createHttpApi({ fetch }).signIn({ email: 'x@example.com', password: 'bad' }), { code: 'UNAUTHENTICATED' });
  assert.equal(calls.some((c) => c.url.endsWith('/v1/auth/refresh')), false);
});

for (const code of ['UNAUTHENTICATED', 'ACCOUNT_DISABLED', 'NOT_INVITED']) {
  test(`HTTP ${code} forgets the CSRF token`, async () => {
    let fail = false;
    const { calls, fetch } = recorder({
      '/v1/me': () => (fail ? response({ error: { code } }, code === 'UNAUTHENTICATED' ? 401 : 403) : response(session)),
      '/v1/auth/refresh': response({ error: { code: 'UNAUTHENTICATED' } }, 401),
    });
    const api = S.createHttpApi({ fetch });
    await api.signIn({ email: 'maya@example.com', password: 'secret' });
    fail = true;
    await assert.rejects(api.me(), { code });
    await api.createUpload({});
    assert.equal(calls.at(-1).headers['X-CSRF-Token'], undefined);
  });
}

test('sign-out forgets the CSRF token even when the network fails', async () => {
  const { calls, fetch } = recorder({ '/v1/auth/logout': () => { throw new Error('offline'); } });
  const api = S.createHttpApi({ fetch });
  await api.signIn({ email: 'maya@example.com', password: 'secret' });
  await assert.rejects(api.signOut(), { code: 'NETWORK_ERROR' });
  await api.createUpload({});
  assert.equal(calls.at(-1).headers['X-CSRF-Token'], undefined);
});

test('a delayed login or private response cannot apply after sign-out', async () => {
  let resolveLogin, resolveMe;
  const { fetch } = recorder({
    '/v1/auth/google': () => new Promise((resolve) => { resolveLogin = resolve; }),
    '/v1/me': () => new Promise((resolve) => { resolveMe = resolve; }),
    '/v1/auth/logout': response({ ok: true }),
  });
  const api = S.createHttpApi({ fetch });
  const login = api.signIn({ email: 'maya@example.com', password: 'secret' });
  await api.signOut();
  resolveLogin(response(signedIn));
  await assert.rejects(login, { code: 'SESSION_CHANGED' });
  const pending = api.me();
  await api.signOut();
  resolveMe(response(session));
  await assert.rejects(pending, { code: 'SESSION_CHANGED' });
});

test('a sign-in response without a session is an explicit server error', async () => {
  const { fetch } = recorder({ '/v1/auth/google': response(session) });
  await assert.rejects(S.createHttpApi({ fetch }).signIn({ email: 'maya@example.com', password: 'secret' }), { code: 'SERVER_ERROR' });
});

test('Google sign-in starts at the API and the login page shows the options it offers', async (t) => {
  assert.equal(S.googleSignInUrl('http://api.test/'), 'http://api.test/v1/auth/google/start');
  const page = component({ ...S, createApi: () => ({ getAuthOptions: async () => ({ google: true, password: false }), me: async () => { throw new S.ApiError('UNAUTHENTICATED', null, 401); } }) });
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  await new Promise((r) => setImmediate(r));
  const v = page.renderVals();
  assert.equal(v.googleEnabled, true);
  assert.equal(v.passwordEnabled, false);
  assert.equal(page.state.route, 'login');
});

test('an auth_error returned by Google sign-in is shown once and removed from the URL', async (t) => {
  const replaced = [];
  const globals = { URLSearchParams };
  const page = component({ ...S, createApi: () => ({ getAuthOptions: async () => ({ google: true, password: true }), me: async () => { throw new S.ApiError('UNAUTHENTICATED', null, 401); } }) }, 'http://api.test', globals);
  t.after(() => page.componentWillUnmount());
  // The page reads window.location / history from its vm context: inject an auth_error.
  const win = vm.runInContext('window', vmContextOf(page));
  win.location = { search: '?auth_error=NOT_INVITED', pathname: '/', hash: '' };
  win.history = { replaceState: (...args) => replaced.push(args[2]) };
  await page.componentDidMount();
  await new Promise((r) => setImmediate(r));
  assert.equal(page.state.loginError, S.ERROR_COPY.NOT_INVITED);
  assert.deepEqual(replaced, ['/']);
});

function component(services, baseUrl = 'http://api.test', globals = {}) {
  const html = fs.readFileSync(path.join(__dirname, 'AI Shorts Generator.dc.html'), 'utf8');
  const script = html.match(/<script type="text\/x-dc"[^>]*>([\s\S]*?)<\/script>/)[1];
  class DCLogic {
    props = {};
    setState(update) { this.state = { ...this.state, ...(typeof update === 'function' ? update(this.state) : update) }; }
  }
  const context = vm.createContext({ DCLogic, URL, window: { ShortsServices: services, SHORTS_CONFIG: { apiBaseUrl: baseUrl } }, setTimeout, clearTimeout, setInterval, clearInterval, ...globals });
  const page = vm.runInContext(script + '\nnew Component()', context);
  contexts.set(page, context);
  return page;
}
const contexts = new WeakMap();
const vmContextOf = (page) => contexts.get(page);

test('startup validates the session and opens the dashboard without another login', async t => {
  const page = component({ ...S, createApi: () => ({ me: async () => session, listProjects: async () => [{ id: 'p1', status: 'draft' }] }) });
  t.after(() => page.componentWillUnmount());
  assert.equal(page.state.route, 'boot');
  await page.componentDidMount();
  assert.equal(page.state.route, 'dashboard');
  assert.equal(page.state.me.user.email, session.user.email);
  assert.equal(page.state.projects[0].id, 'p1');
});

test('startup without a valid session shows a clean login screen', async t => {
  const page = component({ ...S, createApi: () => ({ me: async () => { throw new S.ApiError('UNAUTHENTICATED'); } }) });
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  assert.equal(page.state.route, 'login');
  assert.equal(page.state.me, null);
  assert.equal(page.state.loginError, null);
});

test('session restoration offers a retry on connection failure and then restores the dashboard', async t => {
  let offline = true;
  const page = component({ ...S, createApi: () => ({
    me: async () => { if (offline) throw new S.ApiError('NETWORK_ERROR'); return session; },
    listProjects: async () => [],
  }) });
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  assert.equal(page.state.route, 'boot');
  assert.match(page.state.bootError, /connection.*try again/i);
  assert.equal(page.state.me, null);
  offline = false;
  await page.renderVals().appProps.v.restoreSession();
  assert.equal(page.state.route, 'dashboard');
  assert.equal(page.state.bootError, null);
});

test('a disabled account cannot be restored', async t => {
  const page = component({ ...S, createApi: () => ({ me: async () => { throw new S.ApiError('ACCOUNT_DISABLED'); } }) });
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  assert.equal(page.state.route, 'login');
  assert.equal(page.state.me, null);
  assert.equal(page.state.loginError, S.ERROR_COPY.ACCOUNT_DISABLED);
});

test('a slow startup response cannot reopen the dashboard after logout', async t => {
  let resolveMe;
  const page = component({ ...S, createApi: () => ({
    me: () => new Promise(resolve => { resolveMe = resolve; }),
    signOut: async () => ({ ok: true }),
  }) });
  t.after(() => page.componentWillUnmount());
  const boot = page.componentDidMount();
  await page.signOut();
  resolveMe(session);
  await boot;
  assert.equal(page.state.route, 'login');
  assert.equal(page.state.me, null);
  assert.equal(page.state.projects.length, 0);
});

test('page uses the HTTP client, password form state and server feature flags', async t => {
  const options = [];
  const page = component({ ...S, createApi: config => {
    options.push(config);
    return { signIn: async body => { assert.equal(body.password, 'secret'); return session; }, me: async () => session, listProjects: async () => [] };
  }});
  t.after(() => page.componentWillUnmount());
  page.componentDidMount();
  assert.equal(options[0].mode, 'http');
  assert.equal(options[0].baseUrl, 'http://api.test');
  page.setState({ loginEmail: 'maya@example.com', loginPassword: 'secret' });
  await page.signIn({ preventDefault() {} });
  assert.equal(page.state.route, 'dashboard');
  assert.equal(page.state.loginPassword, '');
  // Sources are uploaded files only: no URL import tab.
  assert.equal(page.renderVals().tabs.length, 2);  // upload, story
  assert.equal(page.renderVals().cannotStart, true);  // nothing chosen yet
  page.setState({ projects: [{ id: 'private' }], transcript: { segments: [] } });
  options[0].onCall({ method: 'getTranscript', ok: false, code: 'UNAUTHENTICATED' });
  assert.equal(page.state.route, 'login');
  assert.equal(page.state.projects.length, 0);
  assert.equal(page.state.transcript, null);
});

test('page shows backend outage and clears password after unsuccessful login', async t => {
  const page = component({ ...S, createApi: () => ({ signIn: async () => { throw new S.ApiError('NETWORK_ERROR'); } }) });
  t.after(() => page.componentWillUnmount());
  page.componentDidMount();
  page.setState({ loginEmail: 'maya@example.com', loginPassword: 'secret' });
  await page.signIn({ preventDefault() {} });
  assert.equal(page.state.route, 'login');
  assert.match(page.state.loginError, /could not connect/);
  assert.equal(page.state.loginPassword, '');
  assert.equal(page.state.loginBusy, false);
});

test('clip preview uses the selected local video and seeks to the suggested clip', async t => {
  const page = component({ ...S, createApi: () => ({}) });
  t.after(() => page.componentWillUnmount());
  page.setState({
    route: 'suggestions', projectId: 'project-1', previewUrls: { 'project-1': 'blob:source-video' },
    clipsRes: { clips: [{ id: 'clip-1', rank: 1, start: 12, end: 32, duration: 20, hook: 'A useful hook', reason: 'A complete thought', combined: 90, scores: { hook: 90, value: 90, standalone: 90, visual: 90 } }] },
  });
  const clip = page.renderVals().clips[0];
  assert.equal(clip.hasVideo, true);
  assert.equal(clip.videoUrl, 'blob:source-video#t=12,32');
  page.setState({ previewId: 'clip-1' });
  // The editor's link keeps only the start, so trimming seeks instead of reloading.
  const pv = page.renderVals().pv;
  assert.equal(pv.videoUrl, 'blob:source-video#t=12');
  assert.equal(pv.start, 12);
  assert.equal(pv.end, 32);
});

test('page and HTTP client work with a live isolated FastAPI backend', { timeout: 20000 }, async t => {
  const backend = path.resolve(__dirname, '../backend');
  const python = path.join(backend, '.venv/bin/python');
  assert.ok(fs.existsSync(python), 'Run make install before running frontend integration tests.');
  const dataDirectory = fs.mkdtempSync(path.join(os.tmpdir(), 'shorts-http-test-'));
  const databaseUrl = 'sqlite+pysqlite:///' + path.join(dataDirectory, 'test.db');
  const server = spawn(python, ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '0'], { cwd: backend, env: { ...process.env, APP_ENV: 'test', DATABASE_URL: databaseUrl, SEED_DEMO_DATA: 'true', ALLOW_PASSWORD_LOGIN: 'true', MEDIA_DIR: path.join(dataDirectory, 'media'), STORY_MODEL: 'demo', STORY_TTS_PROVIDER: 'demo' }, stdio: ['ignore', 'ignore', 'pipe'] });
  t.after(async () => {
    if (server.exitCode === null) {
      const exited = new Promise(resolve => server.once('exit', resolve));
      server.kill('SIGTERM');
      await exited;
    }
    fs.rmSync(dataDirectory, { recursive: true, force: true });
  });
  const baseUrl = await new Promise((resolve, reject) => {
    let logs = '';
    const timer = setTimeout(() => reject(new Error('Backend did not start: ' + logs)), 10000);
    server.once('error', error => { clearTimeout(timer); reject(error); });
    server.once('exit', code => { clearTimeout(timer); reject(new Error(`Backend exited (${code}): ${logs}`)); });
    server.stderr.on('data', chunk => {
      logs += chunk;
      const match = logs.match(/Uvicorn running on (http:\/\/127\.0\.0\.1:\d+)/);
      if (match) { clearTimeout(timer); resolve(match[1]); }
    });
  });
  // Node's fetch has no cookie jar; this one stands in for the browser's (by name and path).
  const jar = new Map();
  const browserFetch = async (url, init = {}) => {
    const { pathname } = new URL(url);
    const cookies = [...jar].filter(([, c]) => pathname.startsWith(c.path)).map(([name, c]) => `${name}=${c.value}`);
    const res = await fetch(url, { ...init, headers: { ...init.headers, ...(cookies.length ? { Cookie: cookies.join('; ') } : {}) } });
    for (const line of res.headers.getSetCookie()) {
      const [pair, ...attrs] = line.split(';').map((part) => part.trim());
      const [name, value] = pair.split('=');
      const path = (attrs.find((a) => a.toLowerCase().startsWith('path=')) || 'path=/').slice(5);
      if (/max-age=0/i.test(line) || value === '' || value === '""') jar.delete(name); else jar.set(name, { value, path });
    }
    return res;
  };
  const storage = memoryStorage();
  const persistentServices = { ...S, createApi: config => S.createApi({ ...config, fetch: browserFetch, storage }) };
  const page = component(persistentServices, baseUrl);
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  assert.equal(page.state.route, 'login');
  page.setState({ loginEmail: 'maya@example.com', loginPassword: 'DemoPass123!' });
  await page.signIn({ preventDefault() {} });
  assert.equal(page.state.route, 'dashboard');
  assert.ok(page.state.projects.some(p => p.status === 'ready'));
  const reloadedPage = component(persistentServices, baseUrl);
  t.after(() => reloadedPage.componentWillUnmount());
  await reloadedPage.componentDidMount();
  assert.equal(reloadedPage.state.route, 'dashboard');
  assert.equal(reloadedPage.state.me.user.email, 'maya@example.com');
  assert.ok(reloadedPage.state.projects.some(p => p.status === 'ready'));
  const ready = page.state.projects.find(p => p.status === 'ready');
  await page.openProject(ready);
  await page.loadTranscript(ready.id);
  assert.ok(page.state.clipsRes.clips.length > 0);
  assert.ok(page.state.transcript.segments.length > 0);
  assert.equal(page.renderVals().tabs.length, 2);  // upload, story
  // The server measures uploads with ffprobe/ffmpeg, so send a real (tiny) 31-second video.
  const clipPath = path.join(dataDirectory, 'demo.mp4');
  const made = spawnSync(python, ['-c', 'import imageio_ffmpeg, subprocess, sys; subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=5:duration=31", "-f", "lavfi", "-i", "sine=duration=31", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", sys.argv[1]], check=True)', clipPath], { cwd: backend });
  assert.equal(made.status, 0, String(made.stderr));
  const clip = fs.readFileSync(clipPath);
  page.setState({ pendingFile: new Blob([clip], { type: 'video/mp4' }) });
  page.setNp({ source: { fileName: 'demo.mp4', title: 'HTTP integration demo', mimeType: 'video/mp4', sizeBytes: clip.length, durationSec: 31, width: 160, height: 120, fps: 5, hasVideo: true, hasAudio: true } });
  await page.start();
  assert.equal(page.state.route, 'processing');
  assert.equal(page.state.uploading, false);
  assert.equal(page.state.np.busy, false);
  assert.equal((await page.api.getStatus(page.state.projectId)).status, 'transcribing');
  const playback = await page.api.getProjectPlayback(page.state.projectId);
  const mediaResponse = await fetch(new URL(playback.url, baseUrl), { headers: { Range: 'bytes=0-4' } });
  assert.equal(mediaResponse.status, 206);
  assert.equal((await mediaResponse.arrayBuffer()).byteLength, 5);
  const measured = (await page.api.getProject(page.state.projectId)).durationSec;
  assert.ok(measured > 30 && measured < 32, 'the server recorded the measured duration: ' + measured);
  await page.cancel();
  assert.equal(page.state.status.status, 'canceled');
  // Story Mode against the real API (offline demo script writer and voice).
  page.newStory();
  await page.loadStoryOptions();
  assert.equal(page.renderVals().story.genres[0].id, 'mystery');
  page.renderVals().story.setForm({ topic: 'a lighthouse keeper who finds a message in a bottle', seconds: 30 });
  await page.createStory();
  assert.equal(page.state.route, 'story');
  const written = page.state.story.current;
  assert.equal(written.status, 'draft');
  assert.ok(written.script.scenes.length >= 3 && written.warnings.length === 0);
  const first = written.script.scenes[0];
  page.renderVals().story.editScene(first.id, 'narration', first.narration + ' It was cold.', 5000);
  await page.flushStoryEdits();
  assert.equal(page.state.story.current.scriptSource, 'edited');
  assert.equal(page.state.story.current.script.scenes[0].narration, first.narration + ' It was cold.');
  assert.equal(page.state.story.saveError, null);
  assert.ok(page.renderVals().story.voices.some(p => p.id === 'demo-low' && p.available));
  page.renderVals().story.editVideo('voicePreset', 'demo-low');
  await page.flushStoryEdits();
  assert.equal(page.state.story.current.defaults.voicePreset, 'demo-low');
  await page.renderVals().story.preview(first.id);
  assert.equal(page.state.story.current.status, 'previewing');  // the worker would pick it up
  assert.equal(page.state.story.current.scenes[0].preview.state, 'queued')
  page.go('stories');
  await page.loadStories();
  assert.deepEqual(page.state.story.list.map(s => s.id), [written.id]);
  await page.api.deleteStory(written.id);
  await page.signOut();
  assert.equal(page.state.route, 'login');
  assert.equal(page.state.projects.length, 0);
  await assert.rejects(page.api.me(), { code: 'UNAUTHENTICATED' });
  await assert.rejects(reloadedPage.api.me(), { code: 'UNAUTHENTICATED' });
  assert.equal(reloadedPage.state.route, 'login');
  const afterLogout = component(persistentServices, baseUrl);
  t.after(() => afterLogout.componentWillUnmount());
  await afterLogout.componentDidMount();
  assert.equal(afterLogout.state.route, 'login');
  assert.equal(storage.items.size, 0);  // nothing is ever kept in browser storage
  assert.equal(jar.size, 0);  // sign-out cleared the session cookies
});

test('redesigned workflow preserves preview selection and the chosen render resolution', async t => {
  const calls = [];
  const page = component({ ...S, createApi: () => ({
    renderClip: async (id, body) => { calls.push({ id, body }); return { filename: 'short.mp4', url: '/media/short', downloadUrl: '/media/download', resolution: body.resolution }; },
    getClips: async () => ({ clips: [], goal: 'educational' }), getProjectPlayback: async () => ({ url: '/media/source' }), getProjectDownloads: async () => [],
  }) });
  t.after(() => page.componentWillUnmount());
  page.componentDidMount();
  page.setState({ me: session, projectId: 'p1', clipsRes: { clips: [{ id: 'c1', rank: 1, start: 4, end: 24, duration: 20, hook: 'A clear hook', scores: { hook: 90, value: 80, standalone: 85, visual: 70 } }] } });
  page.renderVals().clips[0].preview();
  assert.equal(page.state.route, 'editor');
  assert.equal(page.state.previewId, 'c1');
  page.renderVals().appProps.v.setResolution(720);
  await page.renderVals().appProps.v.renderPreview();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].body.resolution, 720);
  assert.equal(page.state.route, 'result');
  assert.equal(page.state.result.downloadUrl, 'http://api.test/media/download');
  assert.equal(page.state.result.hook, 'A clear hook');
  assert.equal(page.state.renderingId, null);
});

test('render failure keeps the editing workspace and offers a readable error', async t => {
  const page = component({ ...S, createApi: () => ({ renderClip: async () => { throw new Error('Source expired. Upload your video again.'); } }) });
  t.after(() => page.componentWillUnmount());
  page.componentDidMount();
  page.setState({ route: 'editor', me: session, projectId: 'p1' });
  await page.renderClip('c1');
  assert.equal(page.state.route, 'editor');
  assert.match(page.state.renderError, /Upload your video again/);
  assert.equal(page.state.renderingId, null);
});

test('a chosen upload can start, and upload probing prevents submission', t => {
  const page = component(S);
  t.after(() => page.componentWillUnmount());
  page.setState({ me: session });
  assert.equal(page.renderVals().cannotStart, true);
  page.setNp({ source: { fileName: 'demo.mp4', title: 'Demo', mimeType: 'video/mp4', sizeBytes: 12, durationSec: 300, width: 1920, height: 1080, fps: 30, hasVideo: true, hasAudio: true } });
  assert.equal(page.renderVals().cannotStart, false);
  page.setNp({ probing: true });
  assert.equal(page.renderVals().cannotStart, true);
});

test('signing out removes rendered media and usage from the redesigned workspace', t => {
  const page = component(S);
  t.after(() => page.componentWillUnmount());
  page.setState({ me: session, renderedClips: [{ url: 'https://private.test/video' }], result: { url: 'https://private.test/video' }, usageEntries: [{ projectId: 'private' }], renderError: 'private title' });
  page.resetSession();
  assert.equal(page.state.renderedClips.length, 0);
  assert.equal(page.state.result, null);
  assert.equal(page.state.usageEntries.length, 0);
  assert.equal(page.state.renderError, null);
});

test('campaign briefs become an editable draft that is saved only on Save campaign', async t => {
  const calls = [];
  const saved = { id: 'cmp_1', name: 'Acme', platform: 'vyro', sources: [], status: 'draft', allowed_platforms: ['tiktok'], required_text: [], required_hashtags: ['#acme'], required_mentions: [], required_links: [], disclosure_placement: 'none', disclosure_seconds: 3, repost_limit: 1 };
  const api = {
    me: async () => session, listProjects: async () => [],
    listCampaigns: async () => calls.some(c => c[0] === 'create') ? [saved] : [],
    extractCampaignBrief: async (body) => { calls.push(['extract', body]); return { draft: { ...saved, cpm: 2.5, id: undefined, sources: undefined }, found: ['name', 'cpm'], missing: ['url'], notes: ['Check the cap.'] }; },
    createCampaign: async (body) => { calls.push(['create', body]); return saved; },
    getProjectDownloads: async () => [],
  };
  const page = component({ ...S, createApi: () => api });
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  page.newCampaign();
  assert.equal(page.state.route, 'campaignEdit');
  page.campaignState({ brief: 'Acme campaign: $2.50 CPM, TikTok only, #acme required in every caption.' });
  await page.extractBrief();
  assert.deepEqual(calls.map(c => c[0]), ['extract']);  // drafting never saves
  assert.equal(page.state.campaigns.form.cpm, 2.5);
  assert.equal(page.state.campaigns.extraction.found.join(','), 'name,cpm');
  page.editCampaignForm({ cpm: '3' });  // the creator corrects a drafted value
  await page.saveCampaign();
  const body = calls.find(c => c[0] === 'create')[1];
  assert.equal(body.cpm, 3);
  assert.equal(body.brief, 'Acme campaign: $2.50 CPM, TikTok only, #acme required in every caption.');
  assert.equal('sources' in body || 'id' in body, false);
  assert.equal(page.state.route, 'campaign');
  assert.equal(page.state.campaigns.currentId, 'cmp_1');
});

test('campaign footage renders with the disclosure flag and is checked before posting', async t => {
  const renders = [], checks = [];
  const campaign = { id: 'cmp_1', name: 'Acme', sources: ['prj_1'], accounts: [{ id: 'cacct_1', platform: 'tiktok', handle: '@me', api: false }], disclosure_placement: 'on_screen', disclosure_text: '#ad', disclosure_seconds: 3 };
  const api = {
    me: async () => session, listProjects: async () => [], listCampaigns: async () => [campaign], getProjectDownloads: async () => [],
    listCampaignPosts: async () => [], listSocialAccounts: async () => socialAccounts,
    renderClip: async (id, body) => { renders.push(body); throw new S.ApiError('COMPLIANCE_FAILED', 'Breaks the brief', 422); },
    checkCampaignClip: async (id, body) => { checks.push(body); return { ok: true, campaignId: id, stage: body.renderId ? 'post' : 'render', rules: [] }; },
  };
  const page = component({ ...S, createApi: () => api });
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  await page.loadCampaigns();
  page.setState({ projectId: 'prj_1', previewId: 'clp_1', clipsRes: { clips: [{ id: 'clp_1', hook: 'Hook' }] } });
  assert.equal(page.renderVals().appProps.v.editorCampaign.id, 'cmp_1');
  page.setBurnDisclosure(true);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(JSON.stringify(checks[0]), JSON.stringify({ projectId: 'prj_1', clipId: 'clp_1', burnDisclosure: true }));
  await page.renderClip('clp_1');
  assert.equal(renders[0].burnDisclosure, true);
  assert.equal(page.state.renderError, 'Breaks the brief');
  page.setState({ projectId: 'prj_other' });  // not campaign footage: no flag is sent
  await page.renderClip('clp_1');
  assert.equal('burnDisclosure' in renders[1], false);
  await page.openCampaign('cmp_1');
  await page.checkRender('rnd_1');
  assert.equal(page.state.campaigns.error, 'Choose the account that will post this clip.');
  page.setCheckInput('rnd_1', { accountId: 'cacct_1', caption: 'Watch #ad' });
  await page.checkRender('rnd_1');
  assert.equal(JSON.stringify(checks[1]), JSON.stringify({ renderId: 'rnd_1', platform: 'tiktok', caption: 'Watch #ad', campaignAccountId: 'cacct_1' }));
  assert.equal(page.state.campaigns.checks.rnd_1.stage, 'post');
});

test('manual posting exports a caption, then logs the live link', async t => {
  const calls = [];
  const campaign = { id: 'cmp_1', name: 'Acme', sources: [], accounts: [{ id: 'cacct_1', platform: 'tiktok', handle: '@me', api: false }] };
  const api = {
    me: async () => session, listProjects: async () => [], listCampaigns: async () => [campaign], getProjectDownloads: async () => [],
    listSocialAccounts: async () => socialAccounts,
    listCampaignPosts: async () => calls.some(c => c[0] === 'post') ? [{ id: 'cpost_1', live_url: 'https://www.tiktok.com/@me/video/1' }] : [],
    exportCampaignClip: async (id, body) => { calls.push(['export', body]); return { filename: 'clip.mp4', downloadUrl: '/v1/rendered/rnd_1?download=true', caption: '#ad Watch this #acme', check: { ok: true, campaignId: id, stage: 'post', rules: [] } }; },
    recordCampaignPost: async (id, body) => { calls.push(['post', body]); return { id: 'cpost_1' }; },
  };
  const page = component({ ...S, createApi: () => api });
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  await page.loadCampaigns();
  await page.openCampaign('cmp_1');
  page.setCheckInput('rnd_1', { accountId: 'cacct_1' });
  await page.exportForManualPost('rnd_1');
  assert.equal(page.state.campaigns.inputs.rnd_1.caption, '#ad Watch this #acme');  // ready to copy
  assert.ok(page.state.campaigns.exports.rnd_1.downloadUrl.startsWith('http'));
  page.setCheckInput('rnd_1', { liveUrl: '  https://www.tiktok.com/@me/video/1 ' });
  await page.recordManualPost('rnd_1');
  assert.equal(JSON.stringify(calls[1][1]), JSON.stringify({ renderId: 'rnd_1', campaignAccountId: 'cacct_1', caption: '#ad Watch this #acme', liveUrl: 'https://www.tiktok.com/@me/video/1' }));
  assert.equal(page.state.campaigns.posts.length, 1);
  assert.equal(page.state.campaigns.inputs.rnd_1.liveUrl, '');
});

test('publishing uses the chosen account when a platform has several', async t => {
  const calls = [];
  const two = { ...socialAccounts, accounts: [...socialAccounts.accounts, { id: 'acct-tiktok-2', platform: 'tiktok', account_name: 'Backup', status: 'connected' }] };
  const page = await publishingPage(t, { listSocialAccounts: async () => two, publishRender: async (id, body) => { calls.push(body); throw new S.ApiError('NETWORK_ERROR'); } });
  assert.equal(page.publishAccount('tiktok').id, 'acct-tiktok');  // the first by default
  page.selectPublishAccount('tiktok', 'acct-tiktok-2');
  page.selectPublishPlatform('tiktok', true);
  page.editPublishSetting('tiktok', 'privacy', 'SELF_ONLY'); page.editPublishSetting('tiktok', 'consent', true);
  await page.publishEverywhere();
  assert.equal(calls[0].targets[0].social_account_id, 'acct-tiktok-2');
});

test('clip factory: folders, scanning, moments and approval go through the API', async t => {
  const calls = [];
  const overview = { folders: [], sources: [{ id: 'src_1', campaign_id: 'cmp_1', name: 'ep.mp4', status: 'imported', error: null, project_id: 'prj_1', project_status: 'ready', moments: 3, created_at: 1 }], stages: { sources_ready: 1 }, cost_today_usd: 0.01, watch_root: '/Users/me/ClipFactory' };
  const moments = [{ id: 'mom_1', rank: 1, score: 8.2, hook: 'Best', hooks: ['Best'], scores: { hook: 9 }, reason: 'Great.', tier: 'escalated', status: 'candidate', start: 0, end: 12, variants: [] }];
  const api = {
    me: async () => session, listProjects: async () => [], listCampaigns: async () => [{ id: 'cmp_1', name: 'Acme', sources: [], accounts: [] }],
    getFactory: async (body, opts) => { calls.push(['get', opts.query]); return overview; },
    addWatchFolder: async (body) => { calls.push(['add', body]); return { ...overview, folders: [{ id: 'wf_1', campaign_id: 'cmp_1', kind: 'local', path: '/Users/me/ClipFactory/acme' }] }; },
    scanWatchFolders: async () => { calls.push(['scan']); return overview; },
    listMoments: async (id) => { calls.push(['moments', id]); return moments; },
    approveMoment: async (id) => { calls.push(['approve', id]); return [{ ...moments[0], status: 'approved', variants: [{ id: 'var_1' }] }]; },
  };
  const page = component({ ...S, createApi: () => api });
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  page.go('factory');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(page.state.factory.data.watch_root, '/Users/me/ClipFactory');
  page.factoryState(f => ({ folder: { ...f.folder, campaignId: 'cmp_1', path: ' acme ' } }));
  await page.addWatchFolder();
  assert.equal(JSON.stringify(calls.find(c => c[0] === 'add')[1]), JSON.stringify({ campaignId: 'cmp_1', kind: 'local', path: 'acme' }));
  assert.equal(page.state.factory.folder.path, '');
  await page.scanFactory();
  await page.openMoments('prj_1');
  assert.equal(page.state.factory.moments[0].hook, 'Best');
  await page.approveMoment('mom_1');
  assert.equal(page.state.factory.moments[0].status, 'approved');
  assert.deepEqual(calls.map(c => c[0]).filter(c => c !== 'get'), ['add', 'scan', 'moments', 'approve']);
});

test('review queue: keyboard approve, reject with a numbered reason, back, edit', async t => {
  const calls = [];
  const card = (id, score) => ({ moment_id: id, campaign_id: 'cmp_1', campaign_name: 'Acme', project_id: 'prj', hook: 'Hook ' + id, score, scores: { hook: 8 }, reason: 'Good.', review_status: null, chosen_variant_id: null,
    variants: [1, 2].map(n => ({ id: id + '_v' + n, number: n, hook_text: 'Line ' + n, caption_preset: 'clean-bold', duration: 15, url: '/v1/rendered/r_' + id + n })) });
  const stats = { decided_today: 0, approved_today: 0, rejected_today: 0, median_seconds_per_clip: null };
  const api = {
    me: async () => session, listProjects: async () => [], listCampaigns: async () => [],
    getReviewQueue: async () => ({ items: [card('m1', 9), card('m2', 8), card('m3', 7)], remaining: 3, reasons: { weak_hook: 'Weak hook', unclear: 'Unclear' }, presets: ['clean-bold', 'creator-pop'], stats }),
    decideMoment: async (id, body) => { calls.push(['decide', id, body]); return { moment_id: id, review_status: body.decision === 'approve' ? 'accepted' : 'rejected', stats }; },
    editVariant: async (id, body) => { calls.push(['edit', id, body]); return { variant_id: id, status: 'queued' }; },
  };
  const page = component({ ...S, createApi: () => api });
  t.after(() => page.componentWillUnmount());
  let clock = 1000;
  page.reviewNow = () => clock;
  await page.componentDidMount();
  page.go('review');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(page.reviewItem().moment_id, 'm1');
  clock += 4200;
  assert.equal(page.reviewKey('v'), true);  // second cut
  assert.equal(page.reviewKey('a'), true);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(JSON.stringify(calls[0]), JSON.stringify(['decide', 'm1', { decision: 'approve', variantId: 'm1_v2', msOnClip: 4200 }]));
  assert.equal(page.reviewItem().moment_id, 'm2');
  page.reviewKey('r');
  assert.equal(page.state.review.mode, 'reject');
  page.reviewKey('2');  // the second quick reason
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls[1][2].reason, 'unclear');
  assert.equal(page.reviewItem().moment_id, 'm3');
  page.reviewKey('k');  // back to m2, still marked rejected
  assert.equal(page.reviewItem().decided, 'rejected');
  page.reviewKey('k');  // m1 shows the approved cut
  assert.equal(page.reviewVariant().id, 'm1_v2');
  page.reviewKey('e');
  assert.equal(page.state.review.mode, 'edit');
  assert.equal(page.reviewKey('a'), false);  // typing in the edit form never triggers shortcuts
  page.reviewState(x => ({ edit: { ...x.edit, hookText: 'Sharper line' } }));
  await page.reviewSaveEdit();
  assert.equal(JSON.stringify(calls[2].slice(0, 2)), JSON.stringify(['edit', 'm1_v2']));
  assert.equal(calls[2][2].hookText, 'Sharper line');
  assert.equal('captionPreset' in calls[2][2], false);  // only what changed is sent
  assert.equal(page.reviewKey('x'), false);
});

test('schedule: limits are saved explicitly, then planning, manual bundles and submissions', async t => {
  const calls = [];
  const account = { account_key: 'handle:tiktok:@me', platform: 'tiktok', label: '@me', social_account_id: null, handle: '@me', campaigns: ['Acme'], limits: null, suggested: { daily_cap: 3, min_spacing_minutes: 180, window_start: '08:00', window_end: '22:00' } };
  const slot = { id: 'slot_1', campaign_id: 'cmp_1', campaign_name: 'Acme', campaign_url: null, account_label: 'TikTok · @me', platform: 'tiktok', variant_id: 'var_1', render_id: 'rnd_1', slot_at: Date.now() + 3600e3, method: 'manual', caption: '#ad Watch', status: 'scheduled', live_url: null, note: null };
  const overview = { upcoming: [slot], bundles_due: [slot], ready_to_submit: [], budget_alerts: [], approved_waiting: 1 };
  const api = {
    me: async () => session, listProjects: async () => [], listCampaigns: async () => [{ id: 'cmp_1', name: 'Acme', sources: [], accounts: [] }],
    getSchedule: async () => overview, listPostingAccounts: async () => [account], getDigest: async () => ({ day: 'today', text: 'Clip Factory digest', bundles_due: [], ready_to_submit: [], budget_alerts: [] }),
    savePostingLimits: async (body) => { calls.push(['limits', body]); return [{ ...account, limits: { daily_cap: body.dailyCap } }]; },
    planSchedule: async (body) => { calls.push(['plan', body]); return { scheduled: [slot], skipped: [{ variant_id: 'var_2', hook: 'Other', reason: 'Set posting limits for @x first.' }] }; },
    getManualBundle: async (id) => ({ slot, downloadUrl: '/v1/rendered/rnd_1?download=true', filename: 'clip.mp4', checklist: ['Post it'] }),
    logSlotLive: async (id, body) => { calls.push(['live', id, body]); return { ...slot, status: 'posted' }; },
    updateSubmission: async (id, body) => { calls.push(['submission', id, body]); return {}; },
  };
  const page = component({ ...S, createApi: () => api });
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  page.go('schedule');
  await new Promise(resolve => setImmediate(resolve));
  const form = page.state.schedule.limits['handle:tiktok:@me'];
  assert.equal(form.dailyCap, 3);  // suggested values prefill the form; nothing is saved yet
  assert.equal(calls.length, 0);
  page.scheduleState(x => ({ limits: { ...x.limits, 'handle:tiktok:@me': { ...form, dailyCap: '2' } } }));
  await page.saveLimits(account);
  assert.equal(JSON.stringify(calls[0][1]), JSON.stringify({ platform: 'tiktok', handle: '@me', dailyCap: 2, minSpacingMinutes: 180, windowStart: '08:00', windowEnd: '22:00', timezone: form.timezone }));
  await page.planSchedule();
  assert.equal(calls[1][1].horizonDays, 3);
  assert.equal(page.state.schedule.planResult.skipped[0].reason, 'Set posting limits for @x first.');
  await page.openBundle('slot_1');
  assert.ok(page.state.schedule.bundle.downloadUrl.startsWith('http'));
  page.scheduleState(x => ({ liveUrls: { ...x.liveUrls, slot_1: ' https://www.tiktok.com/@me/video/1 ' } }));
  await page.logLive('slot_1');
  assert.equal(JSON.stringify(calls[2]), JSON.stringify(['live', 'slot_1', { liveUrl: 'https://www.tiktok.com/@me/video/1' }]));
  assert.equal(page.state.schedule.bundle, null);
  await page.markSubmission('sub_1', 'submitted');
  assert.equal(JSON.stringify(calls[3]), JSON.stringify(['submission', 'sub_1', { status: 'submitted' }]));
});

test('ops: caps and resuming renders go through the API', async t => {
  const calls = [];
  const view = (ai, gpu) => ({ stages: [{ key: 'review_ready', label: 'Ready for review', count: 4 }], budget: { ai: { spent_usd: 1, cap_usd: ai, open: false }, gpu: { spent_usd: 0, cap_usd: gpu, open: false }, renders_paused_until: null },
    cost_days: [], earnings: { days: 30, campaigns: [], total: { estimated_usd: 0, paid_usd: 0, estimated_for_paid_usd: 0, paid_vs_estimate: null } }, runner: null, alerts: [] });
  const api = {
    me: async () => session, listProjects: async () => [],
    getFactoryOps: async () => { calls.push(['ops']); return view(5, 5); },
    saveFactoryCaps: async (body) => { calls.push(['caps', body]); return view(body.dailyAiUsd ?? 5, body.dailyGpuUsd ?? 5); },
    resumeRenders: async () => { calls.push(['resume']); return view(5, 5); },
  };
  const page = component({ ...S, createApi: () => api });
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  page.go('ops');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(page.state.ops.aiCap, '5');  // current caps prefill the fields
  page.opsState({ aiCap: '2.5', gpuCap: '' });
  await page.saveCaps();
  assert.equal(page.state.ops.aiCap, '2.5');
  await page.resumeRenders();
  assert.equal(JSON.stringify(calls), JSON.stringify([['ops'], ['caps', { dailyAiUsd: 2.5, dailyGpuUsd: null }], ['resume']]));
});

test('smart edit: start, nudge a cut, save a version and render a preview', async t => {
  const calls = [];
  const edl = { schema_version: 1, source: { project_id: 'prj_1', duration: 60 }, canvas: { width: 1080, height: 1920, fps: 30 },
    segments: [{ id: 's1', start: 10, end: 12, role: 'body' }, { id: 's2', start: 13, end: 15, role: 'body' }],
    shots: [{ segment: 's1', at: 0, framing: { target: 'face', zoom: 1, cx: 0.4, cy: 0.4, ease: 'cut' } }],
    overlays: [], subtitles: { enabled: true, preset: 'clean-bold' }, audio: { edge_fade_ms: 8 }, meta: { author: 'rules', montage: false } };
  const edit = (patch = {}) => ({ id: 'sme_1', projectId: 'prj_1', clipId: 'clp_1', status: 'ready', error: null, version: 1, edl, fixes: [], timing: { method: 'whisperx', approximate: false, speakers: ['A'], notes: [] }, people: 1, words: [], cuts: [],
    render: { status: null, quality: null, version: null, error: null, seconds: null, renderId: null, previewVersion: null, previewUrl: null }, ...patch });
  const api = {
    me: async () => session, listProjects: async () => [],
    listSmartEdits: async (project, clip) => { calls.push(['list', project, clip]); return []; },
    createSmartEdit: async (project, clip, body) => { calls.push(['create', body.draft, body.aggressiveness]); return edit(); },
    listSmartEditVersions: async () => [{ version: 1, author: 'rules', model: null, fixes: [], createdAt: 1 }],
    checkSmartEdit: async (id, body) => { calls.push(['check', body.edl.segments[0].start]); return { ok: true, fixes: [], errors: [], edl: body.edl }; },
    saveSmartEdit: async (id, body) => { calls.push(['save', body.baseVersion]); return edit({ version: 2, edl: body.edl }); },
    renderSmartEdit: async (id, body) => { calls.push(['render', body.quality]); return edit({ version: 2, render: { status: 'queued', quality: body.quality, version: 2 } }); },
  };
  const page = component({ ...S, createApi: () => api });
  t.after(() => { clearTimeout(page.smartPoller); page.componentWillUnmount(); });
  await page.componentDidMount();
  page.setState({ projectId: 'prj_1', previewId: 'clp_1' });
  await page.openSmartEdit();
  assert.equal(page.state.route, 'smartEdit');
  assert.equal(page.state.smartEdit.edit, null);  // no edit yet: the start form shows
  page.smartState(x => ({ form: { ...x.form, draft: 'rules', aggressiveness: 'high' } }));
  await page.startSmartEdit();
  page.nudgeSegment('s1', 'start', -0.1);
  assert.equal(page.state.smartEdit.draft.segments[0].start, 9.9);
  assert.equal(page.state.smartEdit.edit.edl.segments[0].start, 10);  // the saved version is untouched
  await page.saveSmartEdit();
  assert.equal(page.state.smartEdit.draft, null);
  assert.equal(page.state.smartEdit.edit.version, 2);
  await page.renderSmartEdit('preview');
  assert.equal(page.state.smartEdit.edit.render.status, 'queued');
  assert.equal(JSON.stringify(calls), JSON.stringify([['list', 'prj_1', 'clp_1'], ['create', 'rules', 'high'], ['check', 9.9], ['save', 1], ['render', 'preview']]));
});

test('smart edit: overlays can be swapped and removed; campaign assets upload with a name', async t => {
  const calls = [];
  const edl = { segments: [{ id: 's1', start: 0, end: 5, role: 'body' }], shots: [], subtitles: {}, audio: {}, meta: { author: 'ai' },
    overlays: [{ id: 'o1', asset_id: 'ast_stock', style: 'cutaway', start: 1, end: 3, position: 'full', transition: 'zoom', motion: 'kenburns' }] };
  const library = [{ id: 'ast_stock', source: 'pexels', kind: 'stock', media: 'image' }, { id: 'ast_mug', source: 'campaign', kind: 'campaign', media: 'video', label: 'Mug' }];
  const api = {
    me: async () => session, listProjects: async () => [],
    listSmartEditAssets: async (body, opts) => { calls.push(['assets', opts && opts.query ? opts.query.campaignId : null]); return opts && opts.query ? [] : library; },
    uploadCampaignAsset: async (id, file, opts) => { calls.push(['upload', id, file.name, opts.query.label]); return {}; },
  };
  const page = component({ ...S, createApi: () => api });
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  page.smartState({ edit: { id: 'sme_1', status: 'ready', version: 1, edl, assets: [], moments: [], render: {} } });
  await page.loadSmartLibrary();
  page.swapOverlayAsset('o1', 'ast_mug');
  assert.equal(page.state.smartEdit.draft.overlays[0].asset_id, 'ast_mug');
  assert.equal(page.state.smartEdit.draft.overlays[0].motion, 'none');  // a video doesn't get Ken Burns
  page.setOverlayStyle('o1', 'pip');
  assert.equal(page.state.smartEdit.draft.overlays[0].position, 'top_right');
  page.removeOverlay('o1');
  assert.equal(page.state.smartEdit.draft.overlays.length, 0);
  page.campaignAssetsState('cmp_1', { label: 'Acme Mug' });
  await page.uploadCampaignAsset('cmp_1', { name: 'mug.png', type: 'image/png' });
  assert.equal(page.state.campaignAssets.cmp_1.label, '');
  assert.equal(JSON.stringify(calls), JSON.stringify([['assets', null], ['upload', 'cmp_1', 'mug.png', 'Acme Mug'], ['assets', 'cmp_1']]));
});

test('smart edit: subtitle style, placement, emoji and emphasis edit the draft', async t => {
  const edl = { segments: [{ id: 's1', start: 0, end: 5 }], shots: [], overlays: [], audio: {}, meta: { author: 'ai' },
    subtitles: { enabled: true, preset: 'clean-bold', words_per_line: 3, placement: 'auto', emoji_enabled: false, emoji: { w2: '🔥' }, emphasis: ['w2', 'w5'] } };
  const api = { me: async () => session, listProjects: async () => [], listSubtitleStyles: async () => [{ id: 'clean-bold', label: 'Clean Bold' }, { id: 'boxed', label: 'Boxed' }] };
  const page = component({ ...S, createApi: () => api });
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  page.smartState({ edit: { id: 'sme_1', status: 'ready', version: 1, edl, words: [], assets: [], moments: [], render: {} } });
  await page.loadSubtitleStyles();
  assert.equal(JSON.stringify(page.state.smartEdit.subtitleStyles.map(x => x.id)), JSON.stringify(['clean-bold', 'boxed']));
  page.setSubtitle('preset', 'boxed');
  page.setSubtitle('words_per_line', 1);
  page.setSubtitle('emoji_enabled', true);
  page.removeEmphasis('w5');
  const sub = page.state.smartEdit.draft.subtitles;
  assert.equal(JSON.stringify([sub.preset, sub.words_per_line, sub.emoji_enabled, sub.emphasis]), JSON.stringify(['boxed', 1, true, ['w2']]));
  assert.equal(page.state.smartEdit.edit.edl.subtitles.preset, 'clean-bold');  // saved version untouched until saved
});

test('smart edit: a music bed can be added, set under the voice and removed', async t => {
  const edl = { segments: [], shots: [], overlays: [], subtitles: {}, audio: { edge_fade_ms: 8, music: null }, meta: {} };
  const api = { me: async () => session, listProjects: async () => [], listSmartEditMusic: async () => [{ id: 'calm.mp3', label: 'calm' }] };
  const page = component({ ...S, createApi: () => api });
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  page.smartState({ edit: { id: 'sme_1', status: 'ready', version: 1, edl, words: [], assets: [], moments: [], render: {} } });
  await page.loadSmartMusic();
  assert.equal(page.state.smartEdit.music.length, 1);
  page.setMusic('calm.mp3');
  assert.equal(JSON.stringify(page.state.smartEdit.draft.audio.music), JSON.stringify({ track: 'calm.mp3', under_voice_db: 18 }));
  page.setMusic('calm.mp3', 24);
  assert.equal(page.state.smartEdit.draft.audio.music.under_voice_db, 24);
  page.setMusic(null);
  assert.equal(page.state.smartEdit.draft.audio.music, null);
});

test('report: timer, threshold and typed-in views go through the API', async t => {
  const calls = [];
  const report = { days: 7, campaigns: [{ campaign_id: 'cmp_1', campaign_name: 'Acme', hours: 2, posts: 1, views: 3000, estimated_usd: 6, paid_usd: null, earnings_per_hour: 3, earnings_basis: 'estimated', submission_approval_rate: null, review_approval_rate: 1, deprioritised: false }],
    breakdowns: {}, rejection_reasons: [], review_approval_rate: 1, timer: null, min_earnings_per_hour: 5, guidance: [], posts: [{ submission_id: 'sub_1', campaign_name: 'Acme', platform: 'tiktok', live_url: 'https://www.tiktok.com/@me/video/1', views: null, retention: null, estimated: 0, payout: null, status: 'ready', created_at: 1 }] };
  const api = {
    me: async () => session, listProjects: async () => [], listCampaigns: async () => [{ id: 'cmp_1', name: 'Acme', sources: [], accounts: [] }],
    getReport: async (body, opts) => { calls.push(['report', opts.query.days]); return report; },
    startTimer: async (body) => { calls.push(['start', body]); return { timer: { campaign_id: 'cmp_1', campaign_name: 'Acme', started_at: 1 } }; },
    stopTimer: async () => { calls.push(['stop']); return { timer: null }; },
    enterViews: async (id, body) => { calls.push(['views', id, body]); return { submission_id: id, views: body.views, estimated_earnings_usd: 6 }; },
    saveFactoryPreferences: async (body) => { calls.push(['prefs', body]); return { ...report, min_earnings_per_hour: body.minEarningsPerHour }; },
  };
  const page = component({ ...S, createApi: () => api });
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  page.go('report');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(page.state.report.threshold, '5');  // the saved threshold prefills the field
  page.reportState({ timerCampaign: 'cmp_1' });
  await page.startTimer();
  assert.equal(page.state.report.data.timer.campaign_name, 'Acme');
  await page.stopTimer();
  page.reportState({ views: { sub_1: '3000' } });
  await page.saveViews('sub_1');
  page.reportState({ threshold: '' });
  await page.saveThreshold();
  const sent = calls.filter(c => c[0] !== 'report');
  assert.equal(JSON.stringify(sent), JSON.stringify([['start', { campaignId: 'cmp_1' }], ['stop'], ['views', 'sub_1', { views: 3000 }], ['prefs', { minEarningsPerHour: null }]]));
  assert.equal(calls[0][1], 7);
});

test('the usage page shows this month\'s AI actions and tokens', async t => {
  const ai = { usedActions: 7, limitActions: 100, remainingActions: 93, inputTokens: 12000, outputTokens: 3400 };
  const api = { me: async () => session, listProjects: async () => [], getUsage: async () => ({ usedMinutes: 1, limitMinutes: 60, remainingMinutes: 59, entries: [], ai }) };
  const page = component({ ...S, createApi: () => api });
  t.after(() => page.componentWillUnmount());
  await page.componentDidMount();
  await page.loadUsage();
  assert.equal(page.renderVals().appProps.v.usageAi.usedActions, 7);
  page.resetSession();
  assert.equal(page.state.usageAi, null);
});

test('usage activity converts ledger seconds without inventing minutes', t => {
  const page = component(S);
  t.after(() => page.componentWillUnmount());
  page.setState({ me: session, usageEntries: [{ processedSeconds: 150, adjustmentSeconds: -30, createdAt: Date.now() }] });
  assert.equal(page.renderVals().appProps.v.usageEntries[0].minutes, '2 min');
});

test('late suggestions from another project cannot replace the current project', async t => {
  let resolve;
  const page = component({ ...S, createApi: () => ({ getClips: () => new Promise(r => { resolve = r; }), getProjectPlayback: async () => null, getProjectDownloads: async () => [] }) });
  t.after(() => page.componentWillUnmount());
  page.componentDidMount();
  page.setState({ me: session, projectId: 'old' });
  const request = page.loadClips('old');
  page.setState({ projectId: 'new' });
  resolve({ clips: [{ id: 'old-clip' }] });
  await request;
  assert.equal(page.state.clipsRes, null);
});

test('returning to transcript editing preserves unsaved corrections', t => {
  const page = component(S);
  t.after(() => page.componentWillUnmount());
  page.setState({ projectId: 'p1', transcript: { revision: 1, segments: [{ id: 's1', text: 'Original', start: 0, words: [] }] }, drafts: { s1: 'Corrected name' } });
  page.loadTranscript = () => { throw new Error('Must not discard an existing draft'); };
  page.renderVals().goTranscript();
  assert.equal(page.state.route, 'transcript');
  assert.equal(page.renderVals().segments[0].text, 'Corrected name');
  assert.equal(page.renderVals().notDirty, false);
});

test('a finished render does not pull the user away from another screen', async t => {
  let finish;
  const page = component({ ...S, createApi: () => ({
    renderClip: () => new Promise(resolve => { finish = resolve; }),
    getClips: async () => ({ clips: [] }), getProjectPlayback: async () => null, getProjectDownloads: async () => [],
  }) });
  t.after(() => page.componentWillUnmount());
  page.componentDidMount();
  page.setState({ route: 'editor', projectId: 'p1', previewId: 'c1', me: session });
  const rendering = page.renderClip('c1');
  page.setState({ route: 'settings' });
  finish({ url: '/media/render.mp4' });
  await rendering;
  assert.equal(page.state.route, 'settings');
  assert.equal(page.state.result.url, 'http://api.test/media/render.mp4');
  assert.match(page.state.toast, /Short is ready/);
});


for (const duration of [10800, 10801]) {
  test(`source selection ${duration === 10800 ? 'accepts three hours' : 'rejects more than three hours'}`, t => {
    const video = { duration, videoWidth: 1920, videoHeight: 1080 };
    const page = component(S, 'http://api.test', {
      document: { createElement: () => video },
      URL: { createObjectURL: () => 'blob:long-source', revokeObjectURL() {} },
    });
    t.after(() => page.componentWillUnmount());
    const file = { name: 'long-episode.mp4', type: 'video/mp4', size: 1000 };
    page.onFile({ target: { files: [file] } });
    video.onloadedmetadata();
    assert.equal(page.state.np.probing, false);
    if (duration === 10800) {
      assert.equal(page.state.np.source.durationSec, 10800);
      assert.equal(page.state.pendingFile, file);
      assert.equal(page.state.np.error, null);
    } else {
      assert.equal(page.state.np.source, null);
      assert.equal(page.state.pendingFile, null);
      assert.match(page.state.np.error, /3 hours/);
    }
  });
}

const socialCopy = { youtube: {title:'A faithful title', description:'The actual insight.', hashtags:['#Shorts']}, tiktok: {caption:'The insight in a conversational tone.', hashtags:[]}, x:{text:'A distinct insight for X.'} };
const socialAccounts = {accounts:['youtube','tiktok','x'].map(platform=>({id:'acct-'+platform,platform,account_name:'Creator',status:'connected'})),platforms:['youtube','tiktok','x'].map(platform=>({platform,enabled:true})),copy_available:true};
async function publishingPage(t, overrides={}) {
  const api={me:async()=>session,listProjects:async()=>[],listSocialAccounts:async()=>socialAccounts,getSocialCopy:async()=>({copy:socialCopy,transcript_verified:true,source_transcript:'The actual insight.'}),getPublishingHistory:async()=>[],getTikTokCreatorInfo:async()=>({privacy_options:['SELF_ONLY']}),...overrides};
  const page=component({...S,createApi:()=>api});t.after(()=>page.componentWillUnmount());await page.componentDidMount();
  await page.openPublish({id:'rnd_abc',url:'http://api.test/v1/media/rendered/rnd_abc'});
  return page;
}

test('opening cached publishing copy never posts automatically and selects no platforms',async t=>{
  let publishes=0,generates=0;
  const page=await publishingPage(t,{publishRender:async()=>publishes++,generateSocialCopy:async()=>generates++});
  assert.equal(page.state.route,'publish');assert.equal(Object.keys(page.state.publishing.selected).length,0);
  assert.equal(page.state.publishing.copy.youtube.title,socialCopy.youtube.title);assert.equal(publishes,0);assert.equal(generates,0);
});

test('Publish Everywhere sends only explicit selections and reuses the request key after a network failure',async t=>{
  const calls=[];
  const page=await publishingPage(t,{publishRender:async(...args)=>{calls.push(args);throw new S.ApiError('NETWORK_ERROR');}});
  page.editSocialCopy('x','text','My own reviewed text');page.selectPublishPlatform('x',true);
  await page.publishEverywhere();await page.publishEverywhere();
  assert.equal(calls.length,2);assert.equal(calls[0][1].approved,true);assert.equal(calls[0][1].targets.length,1);
  assert.equal(calls[0][1].targets[0].platform,'x');assert.equal(calls[0][1].targets[0].x.text,'My own reviewed text');
  assert.equal(calls[0][2].idempotencyKey,calls[1][2].idempotencyKey);
});

test('successful admission clears selections and leaves successful platforms out of later batches',async t=>{
  const calls=[];let batch;
  const page=await publishingPage(t,{publishRender:async(id,body)=>{calls.push(body);return batch={id:'batch',created_at:Date.now(),jobs:body.targets.map(target=>({id:'job-'+target.platform,platform:target.platform,status:'published'}))};},getPublishBatch:async()=>batch});
  page.selectPublishPlatform('youtube',true);await page.publishEverywhere();await new Promise(resolve=>setImmediate(resolve));
  assert.equal(Object.keys(page.state.publishing.selected).length,0);
  page.selectPublishPlatform('x',true);await page.publishEverywhere();
  assert.equal(calls[1].targets.length,1);assert.equal(calls[1].targets[0].platform,'x');
});

test('individual regeneration keeps other platform edits and passes transcript approval',async t=>{
  const requests=[];
  const page=await publishingPage(t,{regenerateSocialCopy:async(id,body)=>{requests.push(body);return {copy:{youtube:{...socialCopy.youtube,title:'Another faithful title'}}};}});
  page.editSocialCopy('x','text','My edited X copy');await page.generateSocialCopy('youtube');
  assert.equal(page.state.publishing.copy.x.text,'My edited X copy');assert.equal(page.state.publishing.copy.youtube.title,'Another faithful title');
  assert.equal(requests[0].platforms.join(','),'youtube');assert.equal(requests[0].transcript_confirmed,true);
});

test('late AI output cannot restore private publishing data after logout',async t=>{
  let finish;
  const page=await publishingPage(t,{regenerateSocialCopy:()=>new Promise(resolve=>finish=resolve)});
  const pending=page.generateSocialCopy('x');page.resetSession();finish({copy:{x:{text:'Private late output'}}});await pending;
  assert.equal(page.state.route,'login');assert.equal(Object.keys(page.state.publishing.copy).length,0);
  assert.equal(page.state.social.accounts.length,0);assert.equal(page.state.publishing.history.length,0);
});

test('retry calls only the failed job endpoint',async t=>{
  const retries=[];
  const batch={id:'batch',created_at:Date.now(),jobs:[{id:'yt',platform:'youtube',status:'published'},{id:'x',platform:'x',status:'failed',retryable:true}]};
  const page=await publishingPage(t,{getPublishingHistory:async()=>[batch],retryPublishJob:async id=>retries.push(id),getPublishBatch:async()=>batch});
  await page.retrySocialJob(batch.jobs[1]);assert.deepEqual(retries,['x']);
});

test('posting queue: saves settings, queues only approved selections and opens a Short to edit its captions',async t=>{
  const calls=[];
  const candidates=[{render_id:'rnd_a',title:'Hook A',project_name:'Episode',resolution:1080,duration_sec:31,created_at:1,expires_at:2,url:'/v1/rendered/rnd_a?expires=1&signature=s'},{render_id:'rnd_b',title:'Hook B',project_name:'Episode',resolution:1080,duration_sec:42,created_at:1,expires_at:2}];
  let data={settings:null,items:[],candidates};
  const page=await publishingPage(t,{
    getAutopost:async()=>data,
    saveAutopostSettings:async body=>{calls.push(['save',body]);return data={...data,settings:{...body,tiktok:body.tiktok||null,instagram:{share_to_feed:true}}};},
    queueAutopost:async body=>{calls.push(['queue',body]);return data={...data,items:[{id:'apost_1',render_id:'rnd_a',title:'Hook A',slot_at:Date.now()+3600e3,status:'queued',copy_ready:false,url:candidates[0].url,batch:null}],candidates:[candidates[1]]};},
  });
  page.go('autopost');await new Promise(resolve=>setImmediate(resolve));
  const a=()=>page.state.autopost;
  assert.equal(a().form.platforms.join(','),'youtube,tiktok,x');assert.equal(a().form.tiktok.privacy,'');assert.equal(a().dirty,true);
  // TikTok needs an explicit visibility choice and consent; nothing is preselected.
  page.editAutopost({platforms:['youtube','x'],slots:['08:30','19:00']});
  await page.saveAutopostSettings();
  assert.equal(calls[0][0],'save');assert.equal(calls[0][1].platforms.join(','),'youtube,x');assert.equal('tiktok' in calls[0][1],false);
  assert.equal(a().dirty,false);
  page.setState(s=>({autopost:{...s.autopost,selected:{rnd_a:true}}}));
  await page.queueAutopost();assert.equal(calls.length,1,'nothing is queued without approval');
  page.setState(s=>({autopost:{...s.autopost,approved:true}}));
  await page.queueAutopost();
  assert.equal(JSON.stringify(calls[1]),JSON.stringify(['queue',{render_ids:['rnd_a'],approved:true}]));
  assert.equal(a().approved,false);assert.equal(Object.keys(a().selected).length,0);assert.equal(a().data.items.length,1);
  await page.openPublish({id:'rnd_a',url:'http://api.test/v1/rendered/rnd_a',fromAutopost:true});
  assert.equal(page.state.route,'publish');assert.equal(page.state.result.fromAutopost,true);
});

test('paths with several parameters fill them in order and encode each one', async () => {
  const calls = [];
  const api = S.createHttpApi({ baseUrl: 'http://api.test', storage: null, fetch: async (url, init) => { calls.push({ url, ...init }); return response({}); } });
  await api.saveCaptions('prj 1', 'clp/2', { preset: 'creator-pop' });
  assert.equal(calls[0].url, 'http://api.test/v1/projects/prj%201/clips/clp%2F2/captions');
  assert.equal(calls[0].method, 'PATCH');
  assert.deepEqual(JSON.parse(calls[0].body), { preset: 'creator-pop' });
  await api.listCaptionPresets();
  assert.equal(calls[1].url, 'http://api.test/v1/caption-presets');
});

test('caption helpers mirror backend layout and never move words past neighbours', () => {
  assert.deepEqual(S.captionLines(['most', 'founders', 'hire']), [['most'], ['founders', 'hire']]);
  assert.deepEqual(S.captionLines(['hire', 'for', 'the']), [['hire', 'for', 'the']]);
  const chunk = { words: [{ text: 'teh', start: 1, end: 1.5 }, { text: 'idea', start: 1.5, end: 2 }] };
  assert.deepEqual(S.retimeCaptionText(chunk, 'the idea').words, [{ text: 'the', start: 1, end: 1.5 }, { text: 'idea', start: 1.5, end: 2 }]);
  const split = S.retimeCaptionText(chunk, 'the big idea').words;
  assert.equal(split.length, 3);
  assert.ok(split.every((w) => w.estimated));
  assert.equal(split[0].start, 1);
  assert.equal(split[2].end, 2);
  assert.equal(S.retimeCaptionText(chunk, '   '), null);
  const next = { words: [{ text: 'n', start: 2.05, end: 2.5 }] };
  const { chunks, moved } = S.nudgeCaption([chunk, next], 0, 0.1, 0, 10);
  assert.equal(moved, 0.05);
  assert.equal(chunks[0].words[1].end, 2.05);
  assert.equal(S.nudgeCaption([chunk, next], 1, 0.1, 0, 2.5).moved, 0);
});

test('editor loads captions, commits text on blur, saves edits before rendering', async t => {
  const calls = [];
  const track = { projectId: 'p1', clipId: 'c1', clipStart: 4, clipEnd: 24, preset: 'clean-bold', keepFillers: false, edited: false, stale: false, transcriptRevision: 1,
    chunks: [{ id: 'c0', start: 4, end: 4.6, words: [{ text: 'Most', start: 4, end: 4.3 }, { text: 'foundrs', start: 4.3, end: 4.6 }] }] };
  const presets = [{ id: 'clean-bold', label: 'Clean Bold', description: '', style: { font_name: 'Montserrat ExtraBold' } }];
  const page = component({ ...S, createApi: () => ({
    getCaptions: async (...args) => { calls.push(['get', ...args]); return track; },
    listCaptionPresets: async () => presets,
    saveCaptions: async (id, clipId, body) => { calls.push(['save', id, clipId, body]); return { ...track, edited: true, chunks: body.chunks.map((c, i) => ({ id: 'c' + i, start: c.words[0].start, end: c.words.at(-1).end, words: c.words })) }; },
    renderClip: async (id, body) => { calls.push(['render', id, body]); return { id: 'r1', url: '/m', downloadUrl: '/m?d' }; },
    getClips: async () => ({ clips: [] }), getProjectPlayback: async () => null, getProjectDownloads: async () => [],
  }) });
  t.after(() => page.componentWillUnmount());
  page.componentDidMount();
  page.setState({ me: session, projectId: 'p1', clipsRes: { clips: [{ id: 'c1', rank: 1, start: 4, end: 24, duration: 20, hook: 'Hook', scores: { hook: 90, value: 80, standalone: 85, visual: 70 } }] } });
  page.renderVals().clips[0].preview();
  await new Promise((r) => setImmediate(r));
  assert.equal(JSON.stringify(calls[0]), JSON.stringify(['get', 'p1', 'c1']));
  let c = page.renderVals().appProps.v.captions;
  assert.equal(c.ready, true);
  assert.equal(c.rows[0].text, 'Most foundrs');
  assert.equal(c.presets[0].pressed, true);

  // Typing alone never re-times; committing the same word count keeps real timing.
  c.rows[0].type({ target: { value: 'Most founders' } });
  assert.equal(page.state.captions.dirty, false);
  c = page.renderVals().appProps.v.captions;
  c.rows[0].commit({ target: { value: 'Most founders' } });
  assert.equal(page.state.captions.dirty, true);
  // Objects from the page's vm realm compare by value through JSON.
  assert.equal(JSON.stringify(page.state.captions.draft[0].words[1]), JSON.stringify({ text: 'founders', start: 4.3, end: 4.6 }));

  page.renderVals().appProps.v.captions.framings[1].pick();  // fit
  await page.renderVals().appProps.v.renderPreview();
  const [save, render] = calls.slice(1);
  assert.equal(save[0], 'save');
  assert.equal(save[3].chunks[0].words[1].text, 'founders');
  assert.equal(JSON.stringify(render), JSON.stringify(['render', 'p1', { clipId: 'c1', resolution: 1080, captions: true, framing: 'fit' }]));
  assert.equal(page.state.captions.dirty, false);
});

test('clip length: nudges save in order, preview follows, edited captions need a yes, reset restores AI timing', async t => {
  const calls = [];
  const edited = { projectId: 'p1', clipId: 'c1', clipStart: 4, clipEnd: 24, preset: 'clean-bold', keepFillers: false, edited: true, stale: false, transcriptRevision: 1,
    chunks: [{ id: 'c0', start: 4, end: 4.6, words: [{ text: 'Most', start: 4, end: 4.6 }] }] };
  let resolveFirst;
  const page = component({ ...S, createApi: () => ({
    getCaptions: async () => edited,
    listCaptionPresets: async () => [{ id: 'clean-bold', label: 'Clean Bold', description: '', style: { font_name: 'Montserrat ExtraBold' } }],
    adjustClip: async (id, clipId, body) => {
      calls.push(body);
      if (calls.length === 1) await new Promise((r) => { resolveFirst = r; });
      if (body.reset) throw new Error('reset is sent as times');
      const ai = { aiStart: 4, aiEnd: 24 };
      const back = body.start === 4 && body.end === 24;
      return { clip: { id: 'c1', rank: 1, start: body.start, end: body.end, duration: body.end - body.start, hook: 'Hook', combined: 80, ...(back ? {} : ai) },
        captions: { ...edited, edited: false, clipStart: body.start, clipEnd: body.end } };
    },
    getClips: async () => ({ clips: [] }), getProjectPlayback: async () => null, getProjectDownloads: async () => [],
  }) });
  t.after(() => page.componentWillUnmount());
  page.componentDidMount();
  page.setState({ me: session, projectId: 'p1', project: { id: 'p1', durationSec: 60 }, clipsRes: { clips: [{ id: 'c1', rank: 1, start: 4, end: 24, duration: 20, hook: 'Hook', combined: 80 }] } });
  page.renderVals().clips[0].preview();
  await new Promise((r) => setImmediate(r));
  let tm = page.renderVals().pv.timing;
  assert.equal(tm.lengthLabel, '20.0s');
  assert.equal(tm.adjusted, false);

  // Hand-edited captions: moving the end asks first and changes nothing until confirmed.
  tm.nudge('end', 1);
  tm = page.renderVals().pv.timing;
  assert.equal(tm.confirm, true);
  assert.equal(calls.length, 0);
  tm.cancelReplace();
  assert.equal(page.renderVals().pv.timing.confirm, false);
  page.renderVals().pv.timing.nudge('end', 1);
  page.renderVals().pv.timing.confirmReplace();
  await new Promise((r) => setImmediate(r));
  // The preview uses the new end at once and jumps near it.
  let pv = page.renderVals().pv;
  assert.equal(pv.end, 25);
  assert.equal(pv.timing.seek.at, 22);
  assert.equal(pv.timing.saving, true);
  // Two more clicks while the first save is in flight: only the newest value is sent next.
  pv.timing.nudge('end', 1);
  page.renderVals().pv.timing.nudge('start', -1);
  assert.equal(page.renderVals().pv.timing.lengthLabel, '23.0s');
  resolveFirst();
  for (let i = 0; i < 5; i += 1) await new Promise((r) => setImmediate(r));
  assert.equal(JSON.stringify(calls), JSON.stringify([{ start: 4, end: 25, resetCaptions: true }, { start: 3, end: 26, resetCaptions: false }]));
  pv = page.renderVals().pv;
  assert.equal(pv.timing.saving, false);
  assert.equal(pv.timing.adjusted, true);
  assert.equal(pv.timing.aiLabel, 'AI suggested 0:04.0 – 0:24.0 (20.0s)');
  assert.equal(page.state.captions.track.edited, false);
  assert.equal(page.renderVals().clips[0].range, '0:03 – 0:26');

  // Too short is refused locally; typed values work; reset goes back to the AI timing.
  pv.timing.set('end', 4);
  assert.equal(page.renderVals().pv.timing.error, 'A clip must be at least 3 seconds long.');
  page.renderVals().pv.timing.reset();
  for (let i = 0; i < 5; i += 1) await new Promise((r) => setImmediate(r));
  assert.equal(JSON.stringify(calls.at(-1)), JSON.stringify({ start: 4, end: 24, resetCaptions: false }));
  assert.equal(page.renderVals().pv.timing.adjusted, false);
});

test('LLM highlights without sub-scores show one engagement score and signal note', (t) => {
  const page = component(S);
  t.after(() => page.componentWillUnmount());
  page.setState({ me: session, projectId: 'p1', clipsRes: { clips: [
    { id: 'c1', rank: 1, start: 4, end: 30, duration: 26, hook: 'Hook', reason: 'Why', combined: 87, scores: null, signals: { loudnessLu: 2.4, sceneChanges: 1, adjustment: 0.6 } },
    { id: 'c2', rank: 2, start: 40, end: 70, duration: 30, hook: 'Demo', reason: 'Why', combined: 80, scores: { hook: 90, value: 80, standalone: 85, visual: 70 } },
  ] } });
  const [llm, demo] = page.renderVals().clips;
  assert.equal(JSON.stringify(llm.scores), JSON.stringify([{ label: 'Engagement', value: 87 }]));
  assert.equal(llm.signalNote, 'Energy +2.4 LU · 1 scene change');
  assert.equal(demo.scores.length, 4);
  assert.equal(demo.signalNote, '');
});

test('account deletion needs the exact email, then signs out with a clear summary', async (t) => {
  const calls = [];
  const page = component({ ...S, createApi: () => ({
    deleteAccount: async (body) => { calls.push(body); return { ok: true, revokedPlatforms: ['youtube'], notRevokedPlatforms: ['tiktok'] }; },
  }) });
  t.after(() => page.componentWillUnmount());
  page.componentDidMount();
  page.setState({ me: session, route: 'settings' });
  const v = () => page.renderVals().appProps.v;
  v().accountDeletion.onConfirm({ target: { value: 'someone@example.com' } });
  assert.equal(v().accountDeletion.canDelete, false);
  await page.deleteAccount();
  assert.equal(calls.length, 0);
  v().accountDeletion.onConfirm({ target: { value: ' MAYA@example.com ' } });
  assert.equal(v().accountDeletion.canDelete, true);
  await v().accountDeletion.submit();
  assert.equal(JSON.stringify(calls), JSON.stringify([{ confirmEmail: 'MAYA@example.com' }]));
  assert.equal(page.state.route, 'login');
  assert.equal(page.state.me, null);
  assert.match(page.state.loginError, /deleted/);
  assert.match(page.state.loginError, /TikTok/);
  assert.equal(page.state.accountDeletion.confirm, '');
});

test('the HTTP client sends account deletion as DELETE with a JSON body and CSRF token', async () => {
  const { calls, fetch } = recorder();
  const api = S.createHttpApi({ baseUrl: 'http://api.test', fetch });
  await api.signIn({ email: 'maya@example.com', password: 'secret' });
  await api.deleteAccount({ confirmEmail: 'maya@example.com' });
  const call = calls.at(-1);
  assert.equal(call.method, 'DELETE');
  assert.equal(call.url, 'http://api.test/v1/me');
  assert.equal(call.headers['X-CSRF-Token'], 'csrf-1');
  assert.deepEqual(JSON.parse(call.body), { confirmEmail: 'maya@example.com' });
});

test('schedule time helpers convert local wall-clock input to UTC and back', () => {
  const iso = S.localInputToIso('2026-12-24T18:30');
  assert.equal(new Date(iso).getHours(), 18);
  assert.equal(new Date(iso).getMinutes(), 30);
  assert.equal(S.msToLocalInput(new Date(iso).getTime()), '2026-12-24T18:30');
  assert.equal(S.localInputToIso(''), null);
  assert.equal(S.localInputToIso('not a date'), null);
});

test('scheduling sends scheduled_at, refuses past times locally, and cancels or reschedules', async (t) => {
  const calls = [];
  const scheduled = { id: 'b1', render_id: 'r1', created_at: 1, scheduled_at: Date.now() + 3600e3, jobs: [{ id: 'j1', platform: 'x', status: 'scheduled', scheduled_at: Date.now() + 3600e3 }] };
  const page = component({ ...S, createApi: () => ({
    publishRender: async (id, body, opts) => { calls.push(['publish', body, opts.idempotencyKey]); return scheduled; },
    getPublishBatch: async () => scheduled,
    reschedulePublishBatch: async (id, body) => { calls.push(['reschedule', id, body]); return { ...scheduled, scheduled_at: new Date(body.scheduled_at).getTime() }; },
    cancelPublishBatch: async (id) => { calls.push(['cancel', id]); return { ...scheduled, jobs: [] }; },
  }) });
  t.after(() => page.componentWillUnmount());
  page.componentDidMount();
  page.setState({ me: session, route: 'publish', result: { id: 'r1' }, social: { accounts: [{ id: 'acc-x', platform: 'x' }], platforms: [] },
    publishing: { ...page.state.publishing, selected: { x: true }, copy: { x: { text: 'Hello' } } } });
  page.renderId = () => 'r1';
  const v = () => page.renderVals().appProps.v;

  v().setPublishWhen({ mode: 'schedule', at: S.msToLocalInput(Date.now() - 3600e3) });
  await v().publishEverywhere();
  assert.equal(calls.length, 0);  // past time rejected before any request
  assert.equal(page.state.publishing.error, S.ERROR_COPY.SCHEDULE_IN_PAST);

  const local = S.msToLocalInput(Date.now() + 2 * 3600e3);
  v().setPublishWhen({ at: local });
  await v().publishEverywhere();
  const [kind, body] = calls[0];
  assert.equal(kind, 'publish');
  assert.equal(body.scheduled_at, S.localInputToIso(local));
  assert.equal(JSON.stringify(body.targets.map((target) => target.platform)), '["x"]');
  assert.equal(page.state.publishing.when.mode, 'now');  // next post defaults to "now" again

  page.setState((s) => ({ publishing: { ...s.publishing, history: [scheduled] } }));
  await v().reschedulePublish(scheduled, S.msToLocalInput(Date.now() + 5 * 3600e3));
  assert.equal(calls[1][0], 'reschedule');
  await v().cancelScheduled(scheduled);
  assert.equal(JSON.stringify(calls[2]), JSON.stringify(['cancel', 'b1']));
  assert.equal(page.state.publishing.history.length, 0);  // canceled batch leaves history
});

test('Instagram Reels are composed with caption, hashtags and the feed option', async (t) => {
  const calls = [];
  const page = component({ ...S, createApi: () => ({
    publishRender: async (id, body) => { calls.push(body); return { id: 'b1', render_id: 'r1', created_at: 1, jobs: [] }; },
    getPublishBatch: async () => ({ id: 'b1', render_id: 'r1', created_at: 1, jobs: [] }),
  }) });
  t.after(() => page.componentWillUnmount());
  page.componentDidMount();
  page.setState({ me: session, route: 'publish', result: { id: 'r1' }, social: { accounts: [{ id: 'acc-ig', platform: 'instagram' }], platforms: [] },
    publishing: { ...page.state.publishing, selected: { instagram: true }, copy: { instagram: { caption: 'Hire for tomorrow', hashtags: ['#hiring'] } } } });
  page.renderId = () => 'r1';
  assert.equal(page.state.publishing.settings.instagram.share_to_feed, true);  // default
  page.renderVals().appProps.v.editPublishSetting('instagram', 'share_to_feed', false);
  await page.renderVals().appProps.v.publishEverywhere();
  const target = calls[0].targets[0];
  assert.equal(target.platform, 'instagram');
  assert.equal(target.social_account_id, 'acc-ig');
  assert.equal(JSON.stringify(target.instagram), JSON.stringify({ caption: 'Hire for tomorrow', hashtags: ['#hiring'], share_to_feed: false }));
});

test('every client endpoint exists in the API contract with the same method', () => {
  const spec = fs.readFileSync(path.join(__dirname, '../openapi.yaml'), 'utf8');
  const operations = new Set();
  let current = null;
  for (const line of spec.split('\n')) {
    const pathMatch = line.match(/^  (\/v1\/\S+):$/);
    if (pathMatch) { current = pathMatch[1].replace(/\{\w+\}/g, '{}'); continue; }
    const verb = line.match(/^    (get|post|put|patch|delete):$/);
    if (verb && current) operations.add(verb[1].toUpperCase() + ' ' + current);
    if (/^\S/.test(line)) current = null;
  }
  const missing = S.ENDPOINTS.filter(([, verb, route]) => !operations.has(verb + ' ' + route.replace(/\{\w+\}/g, '{}')));
  assert.deepEqual(missing, []);
});

// Objects made inside the page's VM realm compare as plain JSON.
const plain = (x) => JSON.parse(JSON.stringify(x));

// A story as the API returns it, at a given status/revision, with the editor's view.
function storyFixture(patch = {}) {
  const scenes = [1, 2, 3].map(id => ({ id, narration: `Scene ${id} line one. Line two.`, visual_description: 'Waves.', mood: 'eerie', enabled: true, trimStart: 0, trimEnd: null, image: null, voicePreset: null, stylePreset: null, take: 0 }));
  const sceneInfo = (s) => ({ id: s.id, words: 6, estimatedSeconds: 2.6, voice: 'missing', speechSeconds: null, spokenSeconds: null, wordTimes: [], trimError: null, voicePreset: null, stylePreset: null, thumbnailUrl: null, image: null, preview: { state: 'none', url: null }, error: null, undo: 0 });
  const story = {
    id: 'sty_1', title: 'The Second Bottle', status: 'draft', revision: 1, createdAt: 1, updatedAt: 1,
    genre: 'mystery', targetSeconds: 30, tone: '', topic: 'a bottle', story: null,
    script: { title: 'The Second Bottle', hook: 'Scene 1 line one.', scenes, estimated_seconds: 30 },
    scriptSource: 'generated', wordCount: 18, wordBudget: [65, 75], warnings: [],
    voice: null, voiceJob: { request: null, progress: null, error: null },
    renderJob: { request: null, error: null },
    renderSettings: { background: { kind: 'bundled', id: 'midnight', name: null, projectId: null }, music: null, captionPreset: 'clean-bold', captions: true, titleCard: 'title' },
    lastRenderId: null,
    usage: { script: { seconds: 4.2, inputTokens: 900, outputTokens: 300, cacheReadTokens: 0, costUsd: 0.03, cached: false }, voice: null, render: null, totalCostUsd: 0.03 },
    defaults: { voicePreset: null, stylePreset: null }, totalSeconds: 9, preview: { state: 'none', url: null, error: null }, tasks: 0, previewStalled: false,
    ...patch,
  };
  story.scenes = patch.scenes || story.script.scenes.map(sceneInfo);
  return story;
}

function storyApi(calls) {
  const record = (name, result) => async (...args) => { calls.push([name, ...args]); return typeof result === 'function' ? result(...args) : result; };
  let revision = 1;
  const next = (patch = {}) => storyFixture({ revision: ++revision, ...patch });
  return {
    listStoryGenres: record('genres', { genres: [{ id: 'mystery', label: 'Mystery', defaultTone: 'quiet', moods: [], defaultBackground: 'midnight' }], lengths: [30, 45, 60] }),
    listStoryPresets: record('presets', { voices: [{ id: 'warm-narrator', label: 'Warm narrator', description: 'Calm', provider: 'kokoro', available: true, reason: null }, { id: 'studio-calm', label: 'Studio calm', description: '', provider: 'elevenlabs', available: false, reason: 'Set ELEVENLABS_API_KEY.' }], styles: [{ id: 'clean', label: 'Clean', description: '', captionPreset: 'clean-bold', motion: 'varied' }] }),
    listStoryAssets: record('assets', { backgrounds: [{ kind: 'bundled', id: 'midnight', label: 'Midnight', description: 'Generated loop' }, { kind: 'ai', id: 'flux', label: 'AI pictures', description: 'FLUX' }], music: [], captionPresets: [{ id: 'clean-bold', label: 'Clean Bold' }] }),
    createStory: record('create', () => storyFixture()),
    getStory: record('get', () => storyFixture({ revision })),
    listStoryRenders: record('renders', { renders: [] }),
    updateStoryScene: record('scene', (id, sceneId, body) => {
      const story = storyFixture();
      story.script.scenes = story.script.scenes.map(s => (s.id === sceneId ? { ...s, ...body, revision: undefined } : s));
      return next({ script: story.script });
    }),
    updateStorySettings: record('settings', (id, body) => next({ defaults: { voicePreset: body.voicePreset ?? null, stylePreset: null } })),
    reorderStoryScenes: record('reorder', (id, body) => { const story = storyFixture(); story.script.scenes = body.order.map(i => story.script.scenes.find(s => s.id === i)); return next({ script: story.script }); }),
    duplicateStoryScene: record('duplicate', () => next()),
    deleteStoryScene: record('deleteScene', () => next()),
    undoStoryScene: record('undo', () => next()),
    regenerateStoryScene: record('regenerateScene', () => next({ status: 'previewing', tasks: 1 })),
    previewStoryScene: record('preview', () => next({ status: 'previewing', tasks: 1 })),
    previewStory: record('previewAll', () => next({ status: 'previewing', tasks: 1, preview: { state: 'queued', url: null, error: null } })),
    sampleStoryVoice: record('sample', { url: '/v1/story-files/sty_1/sample/abc?expires=1&signature=s', expiresAt: 1 }),
    listStoryImages: record('library', { images: [] }),
    uploadStoryImage: record('upload', { id: 'img_1', source: 'upload', name: 'a.png', licence: 'own', credit: '', sourceUrl: null, width: 400, height: 600, addedAt: 1, url: '/v1/story-files/sty_1/asset/img_1.png?s' }),
    regenerateStoryScript: record('regenerate', (id, body) => next({ warnings: [] })),
    renderStory: record('render', (id, body) => next({ status: 'rendering' })),
    listStories: record('list', { stories: [] }),
  };
}

async function openedStory(t, patchApi = () => {}) {
  const calls = [];
  const api = storyApi(calls);
  patchApi(api);
  const page = component({ ...S, createApi: () => api });
  t.after(() => page.componentWillUnmount());
  page.componentDidMount();
  page.setState({ me: session });
  page.newStory();
  await page.loadStoryOptions();
  page.renderVals().story.setForm({ topic: 'a bottle', seconds: 30 });
  await page.createStory();
  return { page, api, calls };
}

test('story editor: create, autosave scene and video edits, reorder and render', async t => {
  const { page, api, calls } = await openedStory(t);
  assert.deepEqual(plain(calls.find(c => c[0] === 'create')[1]), { genre: 'mystery', targetSeconds: 30, tone: '', topic: 'a bottle' });
  assert.equal(page.state.route, 'story');
  let v = page.renderVals().story;
  assert.deepEqual(plain(v.scenes.map(s => s.id)), [1, 2, 3]);
  assert.equal(v.selected.id, 1);
  assert.equal(v.costLine, 'Script 4.2 s · $0.0300 — total $0.0300');
  assert.equal(v.voices.length, 2);

  // Typing is shown at once and saved as one request after a pause, with the revision.
  v.select(2);
  v.editScene(2, 'narration', 'A brand new', 5000);
  page.renderVals().story.editScene(2, 'narration', 'A brand new line here.', 5000);
  v = page.renderVals().story;
  assert.equal(v.selected.narration, 'A brand new line here.');
  assert.equal(v.selected.voiceLabel, 'Voice out of date');
  assert.equal(v.saveLabel, 'Saving…');
  await page.flushStoryEdits();
  const saves = calls.filter(c => c[0] === 'scene');
  assert.equal(saves.length, 1);
  assert.deepEqual(plain(saves[0].slice(1)), ['sty_1', 2, { revision: 1, narration: 'A brand new line here.' }]);
  assert.equal(page.renderVals().story.saveLabel, 'All changes saved');

  // Video settings autosave too; reordering sends the new order of ids.
  page.renderVals().story.editVideo('voicePreset', 'warm-narrator');
  await page.flushStoryEdits();
  assert.deepEqual(plain(calls.find(c => c[0] === 'settings')[2]), { revision: 2, voicePreset: 'warm-narrator' });
  await page.renderVals().story.move(2, -1);
  assert.deepEqual(plain(calls.find(c => c[0] === 'reorder')[2]), { revision: 3, order: [2, 1, 3] });
  assert.deepEqual(plain(page.renderVals().story.scenes.map(s => s.id)), [2, 1, 3]);
  await page.renderVals().story.drop(2, 3);
  assert.deepEqual(plain(calls.filter(c => c[0] === 'reorder')[1][2].order), [1, 3, 2]);

  // Render final speaks the scenes that need it, with the saved background.
  v = page.renderVals().story;
  assert.equal(v.renderLabel, 'Voice 3 scenes and render');
  await v.render();
  const rendered = calls.find(c => c[0] === 'render')[2];
  assert.equal(rendered.voiceStale, true);
  assert.deepEqual(plain(rendered.background), { kind: 'bundled', id: 'midnight' });
  assert.equal(rendered.titleCard, 'title');
  assert.equal(page.state.story.current.status, 'rendering');
  assert.equal(page.renderVals().story.jobRunning, true);

  const short = { id: 'rnd_1', url: '/v1/rendered/rnd_1?x', downloadUrl: '/v1/rendered/rnd_1?x&download=true', filename: 's.mp4', durationSec: 32, createdAt: 2, expiresAt: 3 };
  api.getStory = async () => storyFixture({ revision: 9, status: 'rendered', lastRenderId: 'rnd_1' });
  api.listStoryRenders = async () => ({ renders: [short] });
  await page.reloadStory();
  await new Promise(resolve => setImmediate(resolve));
  v = page.renderVals().story;
  assert.equal(v.renders[0].playUrl, 'http://api.test/v1/rendered/rnd_1?x');
  api.listSocialAccounts = async () => ({ accounts: [], platforms: [] });
  api.getSocialCopy = async () => ({ copy: {} });
  api.getPublishingHistory = async () => [];
  await v.publish(v.renders[0]);
  assert.equal(page.state.route, 'publish');
  assert.equal(page.state.result.storyId, 'sty_1');
  page.renderVals().publishBack();
  assert.equal(page.state.route, 'story');
});

test('story editor: a stale save is retried once and a rejected edit is explained', async t => {
  const { page, api, calls } = await openedStory(t);
  let first = true;
  const save = api.updateStoryScene;
  api.updateStoryScene = async (...args) => {
    if (first) { first = false; calls.push(['scene-stale', ...args]); throw new S.ApiError('STALE_REVISION', 'This story changed in another tab.', 409); }
    return save(...args);
  };
  api.getStory = async () => storyFixture({ revision: 7 });
  page.renderVals().story.editScene(1, 'mood', 'calm', 5000);
  await page.flushStoryEdits();
  const retried = calls.filter(c => c[0] === 'scene');
  assert.equal(retried.length, 1);
  assert.deepEqual(plain(retried[0][3]), { revision: 7, mood: 'calm' });
  assert.equal(page.state.story.saveError, null);

  api.updateStoryScene = async () => { throw new S.ApiError('INVALID_INPUT', 'Keep at least one scene switched on.', 422); };
  page.renderVals().story.editScene(1, 'enabled', false, 0);
  await page.flushStoryEdits();
  const v = page.renderVals().story;
  assert.equal(v.saveError, 'Keep at least one scene switched on.');
  assert.equal(v.saveLabel, 'Not saved');
  assert.equal(v.selected.enabled, true);  // the rejected edit is dropped

  // Shorten and a new script still work from the editor.
  page.storyState({ current: storyFixture({ revision: 10, warnings: ['It runs about 63 seconds; Shorts must stay under 60.'] }) });
  assert.equal(page.renderVals().story.canShorten, true);
  await page.renderVals().story.shorten();
  assert.deepEqual(plain(calls.filter(c => c[0] === 'regenerate').map(c => c[2])), [{ revision: 10, shorten: true }]);
});

test('story errors on create stay on screen', async t => {
  const calls = [];
  const api = storyApi(calls);
  const page = component({ ...S, createApi: () => api });
  t.after(() => page.componentWillUnmount());
  page.componentDidMount();
  page.setState({ me: session });
  api.createStory = async () => { throw new S.ApiError('SCRIPT_FAILED', 'Claude couldn’t write a usable script. Try again or rephrase the topic.', 422); };
  page.newStory();
  page.renderVals().story.setForm({ topic: 'a bottle' });
  await page.createStory();
  assert.equal(page.state.route, 'new');
  assert.match(page.state.story.createError, /rephrase the topic/);
  assert.equal(page.state.story.creating, false);
});

test('story editor: previews, regenerate, undo, delete, samples and image uploads', async t => {
  const { page, api, calls } = await openedStory(t);
  let v = page.renderVals().story;
  await v.preview(1);
  assert.deepEqual(plain(calls.find(c => c[0] === 'preview').slice(1)), ['sty_1', 1]);
  assert.equal(page.state.story.current.status, 'previewing');
  assert.equal(page.renderVals().story.jobRunning, false);  // previews never lock editing
  assert.ok(page.storyPoller);  // followed until the preview is ready

  await page.renderVals().story.regenerateScene(2);
  assert.deepEqual(plain(calls.find(c => c[0] === 'regenerateScene').slice(1)), ['sty_1', 2, { revision: 2 }]);
  await page.renderVals().story.undo(2);
  assert.deepEqual(plain(calls.find(c => c[0] === 'undo').slice(1)), ['sty_1', 2, { revision: 3 }]);
  await page.renderVals().story.duplicate(3);
  assert.deepEqual(plain(calls.find(c => c[0] === 'duplicate').slice(1)), ['sty_1', 3, { revision: 4 }]);
  vmContextOf(page).window.confirm = () => true;
  await page.renderVals().story.removeScene(3);
  // (JSON turns the empty body slot into null.)
  assert.deepEqual(plain(calls.find(c => c[0] === 'deleteScene').slice(1)), ['sty_1', 3, null, { query: { revision: 5 } }]);

  await page.renderVals().story.sample('warm-narrator', 1);
  assert.deepEqual(plain(calls.find(c => c[0] === 'sample').slice(1)), ['sty_1', { preset: 'warm-narrator', sceneId: 1 }]);
  assert.equal(page.renderVals().story.sampleClip.url, 'http://api.test/v1/story-files/sty_1/sample/abc?expires=1&signature=s');

  // Uploading needs a file and the rights confirmation; the image goes on the scene.
  v = page.renderVals().story;
  v.select(1);
  page.renderVals().story.startUpload();
  const file = { name: 'a.png', type: 'image/png' };
  page.renderVals().story.setUpload({ file, rights: true, credit: '  Me  ' });
  await page.renderVals().story.submitUpload();
  const upload = calls.find(c => c[0] === 'upload');
  assert.equal(upload[2], file);
  assert.deepEqual(plain(upload[3]), { query: { licence: 'own', rightsConfirmed: 'true', filename: 'a.png', credit: 'Me', sourceUrl: '' } });
  await page.flushStoryEdits();
  assert.deepEqual(plain(calls.filter(c => c[0] === 'scene').at(-1).slice(2)), [1, { revision: calls.filter(c => c[0] === 'scene').at(-1)[3].revision, image: { assetId: 'img_1' } }]);
  assert.equal(page.state.story.upload, null);
  page.renderVals().story.openLibrary();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(plain(page.state.story.library), []);
});

test('story uploads and deletes send query parameters; images go as raw bytes', async () => {
  const { calls, fetch } = recorder();
  const api = S.createHttpApi({ baseUrl: 'http://api.test', fetch });
  await api.signIn({ email: 'maya@example.com', password: 'secret' });
  const image = new Blob(['png-bytes'], { type: 'image/png' });
  await api.uploadStoryImage('sty 1', image, { query: { licence: 'cc-by', rightsConfirmed: 'true', credit: 'Ana & co', sourceUrl: '' } });
  const sent = calls.at(-1);
  assert.equal(sent.url, 'http://api.test/v1/stories/sty%201/images?licence=cc-by&rightsConfirmed=true&credit=Ana+%26+co');
  assert.equal(sent.headers['Content-Type'], 'image/png');
  assert.equal(sent.body, image);
  await api.deleteStoryScene('sty_1', 3, undefined, { query: { revision: 6 } });
  assert.equal(calls.at(-1).url, 'http://api.test/v1/stories/sty_1/scenes/3?revision=6');
  assert.equal(calls.at(-1).method, 'DELETE');
  assert.equal(calls.at(-1).body, undefined);
});
