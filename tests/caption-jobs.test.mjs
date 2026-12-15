import test from 'node:test';
import assert from 'node:assert/strict';
import { CaptionJob, handleCaptions, validSettings, CHUNK_BYTES } from '../worker/caption-jobs.js';

const origin = 'https://prompter.neuralforge.tech', RELAY = 'https://relay/captions/jobs';
const SETTINGS = { language: 'en', translate_to: 'ar', style: 'boxed', position: 'bottom' };

function environment({ allowed = true } = {}) {
  const objects = new Map(), alarms = [];
  const makeStorage = () => {
    const data = new Map(), clone = v => v instanceof Uint8Array ? v.slice() : structuredClone(v);
    const storage = {
      data,
      async get(key) { return Array.isArray(key) ? new Map(key.filter(k => data.has(k)).map(k => [k, clone(data.get(k))])) : clone(data.get(key)); },
      async put(key, value) { if (typeof key === 'object') for (const [k, v] of Object.entries(key)) data.set(k, clone(v)); else data.set(key, clone(value)); },
      async delete(keys) { for (const key of Array.isArray(keys) ? keys : [keys]) data.delete(key); },
      async list({ prefix = '', limit = Infinity } = {}) { return new Map([...data.keys()].filter(k => k.startsWith(prefix)).slice(0, limit).map(k => [k, data.get(k)])); },
      async setAlarm(at) { alarms.push(at); },
      async deleteAll() { data.clear(); },
    };
    return storage;
  };
  const env = {
    GITHUB_TOKEN: 'private-github', GITHUB_OWNER: 'owner', GITHUB_REPO: 'repo', NVIDIA_API_KEY: 'private-nvidia', WHISPER_BRIDGE_KEY: 'private-bridge', ALLOWED_ORIGIN: origin,
    AI_JOBS: { idFromName: v => v, get: () => ({ fetch: async url => Response.json(url.endsWith('/admit') ? { allowed } : { wait: 0 }) }) },
  };
  env.CAPTION_JOBS = { idFromName: v => v, get: id => {
    if (!objects.has(id)) objects.set(id, new CaptionJob({ storage: makeStorage() }, env));
    const object = objects.get(id);
    return { fetch: (...args) => object.fetch(new Request(...args)) };
  } };
  return { env, objects, alarms };
}

const browser = (path, { method = 'GET', body, token, from = origin } = {}) => new Request(RELAY + path, {
  method, headers: { Origin: from, ...(token ? { Authorization: 'Bearer ' + token } : {}), ...(typeof body === 'object' && !(body instanceof Uint8Array) ? { 'Content-Type': 'application/json' } : {}) },
  ...(body === undefined ? {} : { body: body instanceof Uint8Array ? body : JSON.stringify(body) }) });
const runner = (path, { method = 'GET', body, key = 'private-bridge' } = {}) => new Request(RELAY + path, {
  method, headers: { Authorization: 'Bearer ' + key },
  ...(body === undefined ? {} : { body: body instanceof Uint8Array ? body : JSON.stringify(body) }) });

async function withDispatch(fn) {
  const original = globalThis.fetch, dispatched = [];
  globalThis.fetch = async (url, options) => { dispatched.push({ url, body: JSON.parse(options.body), auth: options.headers.Authorization }); return new Response(null, { status: 204 }); };
  try { return await fn(dispatched); } finally { globalThis.fetch = original; }
}

test('settings are validated: no automatic language, fixed designs and positions', () => {
  assert.deepEqual(validSettings(SETTINGS), { ...SETTINGS, size: 1 });
  assert.equal(validSettings({ ...SETTINGS, size: 1.35 }).size, 1.35);
  assert.equal(validSettings({ ...SETTINGS, size: 3 }), null);
  assert.equal(validSettings({ ...SETTINGS, size: 'huge' }), null);
  // Translation is Riva only: pairs it cannot translate are refused, plain subtitles are fine.
  assert.equal(validSettings({ ...SETTINGS, translate_to: 'ur' }), null);
  assert.equal(validSettings({ ...SETTINGS, language: 'fa', translate_to: 'en' }), null);
  assert.equal(validSettings({ ...SETTINGS, language: 'ur', translate_to: null }).language, 'ur');
  assert.equal(validSettings({ ...SETTINGS, language: 'auto' }), null);
  assert.equal(validSettings({ ...SETTINGS, style: 'drop-shadow;evil' }), null);
  assert.equal(validSettings({ ...SETTINGS, position: 'left' }), null);
  assert.equal(validSettings({ ...SETTINGS, translate_to: 'en' }).translate_to, null);
});

test('config reports availability and limits; missing bindings disable creation', async () => {
  const { env } = environment();
  const config = await (await handleCaptions(new Request('https://relay/captions/config'), env)).json();
  assert.equal(config.available, true); assert.equal(config.keep_minutes, 60); assert.equal(config.chunk_bytes, CHUNK_BYTES);
  const off = { ...env, CAPTION_JOBS: undefined };
  assert.equal((await (await handleCaptions(new Request('https://relay/captions/config'), off)).json()).available, false);
  assert.equal((await handleCaptions(browser('', { method: 'POST', body: { source: 'upload', size: 10, settings: SETTINGS } }), off)).status, 503);
});

test('creation checks origin, size, settings, links and the hourly limit', async () => {
  const { env } = environment();
  const create = (body, from) => handleCaptions(new Request(RELAY, { method: 'POST', headers: { Origin: from || origin, 'Content-Type': 'application/json' }, body: JSON.stringify(body) }), env);
  assert.equal((await create({ source: 'upload', size: 10, settings: SETTINGS }, 'https://evil.test')).status, 403);
  assert.equal((await create({ source: 'upload', size: 300 * 1024 * 1024, settings: SETTINGS })).status, 400);
  assert.equal((await create({ source: 'upload', size: 10 })).status, 400);
  assert.equal((await create({ source: 'upload', size: 10, settings: { ...SETTINGS, language: 'auto' } })).status, 400);
  assert.equal((await create({ source: 'link', url: 'https://youtu.be/abc' })).status, 400);
  assert.equal((await create({ source: 'link', url: 'javascript:alert(1)' })).status, 400);
  const limited = environment({ allowed: false });
  const response = await handleCaptions(new Request(RELAY, { method: 'POST', headers: { Origin: origin }, body: JSON.stringify({ source: 'upload', size: 10, settings: SETTINGS }) }), limited.env);
  assert.equal(response.status, 429);
});

test('upload job: chunks, start, runner processing, private download and cleanup', async () => {
  const { env, objects } = environment();
  await withDispatch(async dispatched => {
    const size = CHUNK_BYTES + 5;
    const created = await handleCaptions(browser('', { method: 'POST', body: { source: 'upload', size, name: 'My clip.mp4', settings: SETTINGS } }), env);
    assert.equal(created.status, 201);
    const { job_id: id, token, chunk_count } = await created.json();
    assert.equal(chunk_count, 2); assert.equal(dispatched.length, 0);
    const storage = objects.get(id).storage;

    // Only the creating browser may upload or start.
    assert.equal((await handleCaptions(browser(`/${id}/source/0`, { method: 'PUT', body: new Uint8Array(CHUNK_BYTES), token: 'wrong' }), env)).status, 403);
    assert.equal((await handleCaptions(browser(`/${id}/source/0`, { method: 'PUT', body: new Uint8Array(CHUNK_BYTES), token, from: 'https://evil.test' }), env)).status, 403);
    assert.equal((await handleCaptions(browser(`/${id}/start`, { method: 'POST', body: {}, token }), env)).status, 409);
    assert.equal((await handleCaptions(browser(`/${id}/source/1`, { method: 'PUT', body: new Uint8Array(4), token }), env)).status, 400);
    const first = new Uint8Array(CHUNK_BYTES).fill(7), last = new Uint8Array([1, 2, 3, 4, 5]);
    assert.equal((await handleCaptions(browser(`/${id}/source/0`, { method: 'PUT', body: first, token }), env)).status, 200);
    assert.equal((await handleCaptions(browser(`/${id}/source/1`, { method: 'PUT', body: last, token }), env)).status, 200);
    // The browser cannot read the source back or act as the runner.
    assert.equal((await handleCaptions(browser(`/${id}/source/0`, { token }), env)).status, 403);
    assert.equal((await handleCaptions(browser(`/${id}/manifest`, { token }), env)).status, 403);

    const started = await handleCaptions(browser(`/${id}/start`, { method: 'POST', body: {}, token }), env);
    assert.equal(started.status, 202);
    assert.equal(dispatched.length, 1);
    assert.deepEqual(dispatched[0].body, { event_type: 'caption-job', client_payload: { job_id: id } });
    assert.equal((await handleCaptions(browser(`/${id}/source/0`, { method: 'PUT', body: first, token }), env)).status, 409);

    // Runner side.
    assert.equal((await handleCaptions(runner(`/${id}/manifest`, { key: 'nope' }), env)).status, 403);
    const manifest = await (await handleCaptions(runner(`/${id}/manifest`), env)).json();
    assert.deepEqual(manifest.settings, { ...SETTINGS, size: 1 }); assert.equal(manifest.size, size); assert.equal(manifest.chunk_count, 2);
    const chunk0 = new Uint8Array(await (await handleCaptions(runner(`/${id}/source/0`), env)).arrayBuffer());
    const chunk1 = new Uint8Array(await (await handleCaptions(runner(`/${id}/source/1`), env)).arrayBuffer());
    assert.equal(chunk0.length, CHUNK_BYTES); assert.equal(chunk0[100], 7); assert.deepEqual([...chunk1], [1, 2, 3, 4, 5]);

    assert.equal((await handleCaptions(runner(`/${id}/frame`, { method: 'PUT', body: new Uint8Array([1, 2, 3]) }), env)).status, 400);
    assert.equal((await handleCaptions(runner(`/${id}/frame`, { method: 'PUT', body: new Uint8Array([0xff, 0xd8, 0xff, 0xd9]) }), env)).status, 200);
    assert.equal((await handleCaptions(runner(`/${id}/progress`, { method: 'POST', body: { stage: 'rendering', progress: 2 } }), env)).status, 400);
    assert.equal((await handleCaptions(runner(`/${id}/progress`, { method: 'POST', body: { stage: 'transcribing', progress: 0.3, message: 'Working', preview: { width: 1080, height: 1920, duration: 12.5 } } }), env)).status, 200);
    const running = await (await handleCaptions(browser(`/${id}`), env)).json();
    assert.equal(running.status, 'running'); assert.equal(running.stage, 'transcribing'); assert.deepEqual(running.preview, { width: 1080, height: 1920, duration: 12.5 });
    assert.ok(!JSON.stringify(running).includes(token));
    assert.equal((await handleCaptions(browser(`/${id}/frame`), env)).headers.get('Content-Type'), 'image/jpeg');

    const video = new Uint8Array(1500000).map((_, i) => i % 251);
    assert.equal((await handleCaptions(runner(`/${id}/output/0`, { method: 'PUT', body: video }), env)).status, 200);
    const result = { cues: [{ start: 0, end: 1, text: 'Hello' }], translated_cues: [{ start: 0, end: 1, text: 'ہیلو' }],
      files: { 'subtitles.srt': '1\n00:00:00,000 --> 00:00:01,000\nHello\n', 'translated.srt': '1\n00:00:00,000 --> 00:00:01,000\nہیلو\n' },
      timing_quality: 'word', video: { name: 'My_clip-subtitled-ur.mp4', size: video.length + 1, chunks: 1 } };
    assert.equal((await handleCaptions(runner(`/${id}/result`, { method: 'POST', body: result }), env)).status, 409);
    assert.equal((await handleCaptions(runner(`/${id}/result`, { method: 'POST', body: { ...result, files: { 'evil.sh': 'x' } } }), env)).status, 400);
    result.video.size = video.length;
    assert.equal((await handleCaptions(runner(`/${id}/result`, { method: 'POST', body: result }), env)).status, 200);

    // Source and secrets are gone as soon as the video is ready; the result expires in an hour.
    assert.ok(![...storage.data.keys()].some(k => k.startsWith('src')));
    assert.ok(!storage.data.has('private'));
    const done = await (await handleCaptions(browser(`/${id}`), env)).json();
    assert.equal(done.status, 'done'); assert.deepEqual(done.files.sort(), ['subtitles.srt', 'translated.srt']);
    assert.ok(done.expires - Date.now() > 59 * 60 * 1000 && done.expires - Date.now() <= 60 * 60 * 1000);

    const download = await handleCaptions(browser(`/${id}/video`), env);
    assert.equal(download.status, 200);
    assert.equal(download.headers.get('Content-Disposition'), 'attachment; filename="My_clip-subtitled-ur.mp4"');
    const bytes = new Uint8Array(await download.arrayBuffer());
    assert.equal(bytes.length, video.length); assert.equal(bytes[1000], 1000 % 251);
    assert.match(await (await handleCaptions(browser(`/${id}/files/translated.srt`), env)).text(), /ہیلو/);
    assert.equal((await handleCaptions(runner(`/${id}/progress`, { method: 'POST', body: { stage: 'saving', progress: 0.9 } }), env)).status, 409);

    // After the hour the alarm deletes everything.
    const job = storage.data.get('job'); storage.data.set('job', { ...job, expires: Date.now() - 1 });
    assert.equal((await handleCaptions(browser(`/${id}`), env)).status, 404);
    await objects.get(id).alarm();
    assert.equal(storage.data.size, 0);
  });
});

test('link job: dispatch at creation, preview, settings chosen later, cancel stops the runner', async () => {
  const { env, objects } = environment();
  await withDispatch(async dispatched => {
    const url = 'https://www.facebook.com/watch/?v=123456789';
    const created = await (await handleCaptions(browser('', { method: 'POST', body: { source: 'link', url } }), env)).json();
    const { job_id: id, token } = created;
    assert.equal(dispatched.length, 1);
    const status = await (await handleCaptions(browser(`/${id}`), env)).json();
    assert.equal(status.status, 'fetching'); assert.ok(!JSON.stringify(status).includes('facebook'));
    const manifest = await (await handleCaptions(runner(`/${id}/manifest`), env)).json();
    assert.equal(manifest.source_url, url); assert.equal(manifest.settings, null);

    await handleCaptions(runner(`/${id}/progress`, { method: 'POST', body: { stage: 'awaiting_settings', progress: 0.08, preview: { width: 1280, height: 720, duration: 30 } } }), env);
    assert.equal((await (await handleCaptions(browser(`/${id}`), env)).json()).status, 'awaiting_settings');
    assert.equal((await handleCaptions(browser(`/${id}/start`, { method: 'POST', body: { settings: { ...SETTINGS, language: 'auto' } }, token }), env)).status, 400);
    const started = await handleCaptions(browser(`/${id}/start`, { method: 'POST', body: { settings: SETTINGS }, token }), env);
    assert.equal(started.status, 202); assert.equal((await started.json()).status, 'queued');
    assert.equal(dispatched.length, 1);
    assert.deepEqual((await (await handleCaptions(runner(`/${id}/manifest`), env)).json()).settings, { ...SETTINGS, size: 1 });

    assert.equal((await handleCaptions(browser(`/${id}/cancel`, { method: 'POST', body: {}, token: 'wrong' }), env)).status, 403);
    assert.equal((await (await handleCaptions(browser(`/${id}/cancel`, { method: 'POST', body: {}, token }), env)).json()).status, 'cancelled');
    assert.equal((await handleCaptions(runner(`/${id}/progress`, { method: 'POST', body: { stage: 'transcribing', progress: 0.2 } }), env)).status, 409);
    assert.equal((await (await handleCaptions(runner(`/${id}/manifest`), env)).json()).source_url, null);
    assert.ok(!objects.get(id).storage.data.has('private'));
  });
});

test('runner failures map to friendly messages and unfinished jobs time out', async () => {
  const { env, objects } = environment();
  await withDispatch(async () => {
    const { job_id: id } = await (await handleCaptions(browser('', { method: 'POST', body: { source: 'link', url: 'https://example.org/video/1' } }), env)).json();
    await handleCaptions(runner(`/${id}/output/0`, { method: 'PUT', body: new Uint8Array(10) }), env);
    await handleCaptions(runner(`/${id}/fail`, { method: 'POST', body: { code: 'no_speech' } }), env);
    const failed = await (await handleCaptions(browser(`/${id}`), env)).json();
    assert.equal(failed.status, 'error'); assert.match(failed.message, /No speech/);
    assert.ok(![...objects.get(id).storage.data.keys()].some(k => k.startsWith('out')));

    const upload = await (await handleCaptions(browser('', { method: 'POST', body: { source: 'upload', size: 10, settings: SETTINGS } }), env)).json();
    await objects.get(upload.job_id).alarm();
    const timedOut = await (await handleCaptions(browser(`/${upload.job_id}`), env)).json();
    assert.equal(timedOut.status, 'error'); assert.match(timedOut.message, /did not finish in time/);
  });
});

test('unknown routes, bad ids and wrong methods are refused', async () => {
  const { env } = environment();
  assert.equal((await handleCaptions(browser('/not-a-uuid'), env)).status, 404);
  assert.equal((await handleCaptions(browser('/12345678-1234-4123-8123-123456789abc/../../etc'), env)).status, 404);
  assert.equal((await handleCaptions(browser('/12345678-1234-4123-8123-123456789abc/video', { method: 'POST', body: {} }), env)).status, 405);
  assert.equal((await handleCaptions(browser('/12345678-1234-4123-8123-123456789abc'), env)).status, 404);
});
