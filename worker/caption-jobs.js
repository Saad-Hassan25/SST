// Guided caption jobs: a whole video goes in, a subtitled MP4 comes out.
//
// Browser: create -> (upload the video in chunks) -> start with settings -> poll -> download.
// Runner:  manifest -> source chunks -> frame -> progress -> output chunks -> result | fail.
//
// Everything lives in one Durable Object per job. Media is stored as raw byte pieces
// (one storage value each). The source is deleted as soon as the runner finishes;
// the rest is deleted one hour after the job completes or fails.
import { videoLink } from './media-jobs.js';
import { writeLarge, readLarge } from './ai.js';

export const CHUNK_BYTES = 8 * 1024 * 1024;   // one browser upload / runner download request
export const MAX_SOURCE_BYTES = 250 * 1024 * 1024;
const PIECE_BYTES = 1024 * 1024;              // one storage value
const KEEP_MS = 60 * 60 * 1000;                // results are deleted an hour after completion
const UPLOAD_WINDOW_MS = 30 * 60 * 1000;
const LINK_WINDOW_MS = 40 * 60 * 1000;          // fetch + up to 20 minutes waiting for settings
const RUN_WINDOW_MS = 75 * 60 * 1000;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
export const LANGUAGES = new Set('en ar ur hi es es-us fr de it pt pt-br ru zh zh-tw ja ko nl sv da fi no pl tr vi th id ms cs ro uk el hu bg hr sk sl et lv lt fa'.split(' '));
// Translation is done by NVIDIA Riva only; these are the languages it translates.
export const TRANSLATABLE = new Set('en ar bg cs da de el es es-us et fi fr hi hr hu id it ja ko lt lv nl no pl pt pt-br ro ru sk sl sv th tr uk vi zh zh-tw'.split(' '));
const STYLES = new Set(['classic', 'bold', 'boxed', 'yellow']);
const POSITIONS = new Set(['bottom', 'middle', 'top']);
const SIZE_MIN = 0.6, SIZE_MAX = 1.6;               // multiplier on each design's default text size
const STAGES = new Set(['fetching', 'awaiting_settings', 'transcribing', 'translating', 'rendering', 'saving']);
const FILES = new Set(['transcript.txt', 'subtitles.srt', 'subtitles.vtt', 'translation.txt', 'translated.srt', 'translated.vtt']);
const ACTIVE = new Set(['uploading', 'fetching', 'awaiting_settings', 'queued', 'running']);
const FAILURES = {
  source_unavailable: 'This video could not be downloaded. Check that the link is public; private, login-required or region-blocked videos may be unavailable.',
  source_limit: 'This video is longer than 20 minutes or larger than the size limit. Use a shorter video.',
  source_unreadable: 'This file could not be read as a video. Try an MP4, MOV or WEBM file.',
  source_incomplete: 'The upload did not arrive complete. Please try again.',
  not_video: 'This file has no video track. Choose a video file.',
  no_audio: 'This video has no sound to transcribe.',
  no_speech: 'No speech was found in this video. Check the spoken language and try again.',
  speech_failed: 'The speech service could not transcribe this video. Check the spoken language and try again.',
  translation_failed: 'The translation could not be completed. Please try again in a few minutes.',
  render_failed: 'The subtitles could not be added to this video. Try an MP4 file.',
  settings_timeout: 'No settings were chosen within 20 minutes, so the video was deleted. Load it again to continue.',
  cancelled: 'This job was stopped and its files deleted.',
  processing: 'Processing could not finish. Please try again.',
};

const reply = (value, status = 200) => Response.json(value, { status });
const fail = (message, status = 400) => Object.assign(new Error(message), { status });
export const captionsAvailable = env => !!(env.CAPTION_JOBS && env.AI_JOBS && env.WHISPER_BRIDGE_KEY && env.GITHUB_TOKEN && env.NVIDIA_API_KEY);

export function validSettings(value) {
  if (!value || typeof value !== 'object') return null;
  const language = String(value.language || ''), target = value.translate_to ? String(value.translate_to) : null;
  const size = value.size === undefined || value.size === null ? 1 : Number(value.size);
  if (!LANGUAGES.has(language) || (target && !LANGUAGES.has(target)) || !STYLES.has(value.style) || !POSITIONS.has(value.position)) return null;
  if (!Number.isFinite(size) || size < SIZE_MIN || size > SIZE_MAX) return null;
  if (target && target !== language && (!TRANSLATABLE.has(language) || !TRANSLATABLE.has(target))) return null;
  return { language, translate_to: target && target !== language ? target : null, style: value.style, position: value.position, size: Math.round(size * 100) / 100 };
}

async function jsonBody(request, limit = 8000) {
  const text = await request.text();
  if (text.length > limit) throw fail('Request is too large.', 413);
  try { return JSON.parse(text || '{}'); } catch { throw fail('Invalid request.'); }
}

export async function handleCaptions(request, env) {
  const path = new URL(request.url).pathname;
  if (path === '/captions/config' && request.method === 'GET')
    return reply({ available: captionsAvailable(env), chunk_bytes: CHUNK_BYTES, max_bytes: MAX_SOURCE_BYTES, max_seconds: 1200, keep_minutes: KEEP_MS / 60000 });
  if (!captionsAvailable(env)) return reply({ error: 'Subtitled video jobs are not configured yet.' }, 503);
  try {
    if (path === '/captions/jobs' && request.method === 'POST') {
      if (request.headers.get('Origin') !== env.ALLOWED_ORIGIN) throw fail('Origin not allowed.', 403);
      const input = await jsonBody(request);
      const settings = input.settings ? validSettings(input.settings) : null;
      if (input.settings && !settings) throw fail('Choose the spoken language, subtitle language, design and position.');
      let job;
      if (input.source === 'upload') {
        const size = Number(input.size);
        if (!Number.isInteger(size) || size < 1 || size > MAX_SOURCE_BYTES) throw fail('Choose a video up to 250 MB.');
        if (!settings) throw fail('Choose your settings before uploading.');
        job = { source_type: 'upload', size, chunk_count: Math.ceil(size / CHUNK_BYTES), name: String(input.name || 'video').replace(/[\x00-\x1f\x7f]/g, ' ').trim().slice(0, 120) };
      } else if (input.source === 'link') {
        job = { source_type: 'link', source_url: videoLink(input.url), name: '' };
      } else throw fail('Choose a video file or a video link.');
      const quota = env.AI_JOBS.get(env.AI_JOBS.idFromName('quota'));
      const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(request.headers.get('CF-Connecting-IP') || 'local'));
      const ip = [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, '0')).join('');
      if (!(await (await quota.fetch('https://ai.internal/admit', { method: 'POST', body: JSON.stringify({ ip }) })).json()).allowed)
        throw fail('Hourly limit reached. Try again later.', 429);
      const id = crypto.randomUUID(), token = crypto.randomUUID() + crypto.randomUUID();
      const created = await env.CAPTION_JOBS.get(env.CAPTION_JOBS.idFromName(id)).fetch('https://captions.internal/create', {
        method: 'POST', body: JSON.stringify({ ...job, id, token, settings }) });
      if (!created.ok) return created;
      return reply({ job_id: id, token, chunk_bytes: CHUNK_BYTES, chunk_count: job.chunk_count || 0 }, 201);
    }

    const match = path.match(/^\/captions\/jobs\/([^/]+)(?:\/(source\/\d+|output\/\d+|files\/[a-z.]+|frame|video|start|cancel|manifest|progress|quota|result|fail))?$/);
    if (!match || !UUID.test(match[1])) return reply({ error: 'Job not found.' }, 404);
    const action = match[2] || 'status', method = request.method;
    const runner = ['manifest', 'progress', 'quota', 'result', 'fail'].includes(action) || action.startsWith('output/') ||
      (action.startsWith('source/') && method === 'GET') || (action === 'frame' && method === 'PUT');
    if (runner && request.headers.get('Authorization') !== 'Bearer ' + env.WHISPER_BRIDGE_KEY) throw fail('Runner authentication required.', 403);
    if (!runner && method !== 'GET' && request.headers.get('Origin') !== env.ALLOWED_ORIGIN) throw fail('Origin not allowed.', 403);
    const allowed = action === 'manifest' || action === 'status' || action === 'video' || action.startsWith('files/') ? 'GET'
      : action === 'frame' ? (runner ? 'PUT' : 'GET') : action.startsWith('source/') ? (runner ? 'GET' : 'PUT') : action.startsWith('output/') ? 'PUT' : 'POST';
    if (method !== allowed) throw fail('Method not allowed.', 405);
    const binary = action.startsWith('source/') || action.startsWith('output/') || action === 'frame';
    if (method !== 'GET' && Number(request.headers.get('Content-Length') || 0) > (binary ? CHUNK_BYTES : 4000000)) throw fail('Upload is too large.', 413);
    const headers = { 'X-Runner': runner ? 'yes' : 'no', 'X-Token': runner ? '' : (request.headers.get('Authorization') || '').replace(/^Bearer /, '') };
    return env.CAPTION_JOBS.get(env.CAPTION_JOBS.idFromName(match[1])).fetch('https://captions.internal/' + action, {
      method, headers, ...(method === 'GET' ? {} : { body: request.body, duplex: 'half' }) });
  } catch (error) {
    return reply({ error: error.status ? error.message : 'The request was invalid. Please retry.' }, error.status || 400);
  }
}

export class CaptionJob {
  constructor(ctx, env) { this.ctx = ctx; this.env = env; this.storage = ctx.storage; }

  async putBytes(prefix, bytes) {
    const entries = {};
    for (let i = 0, k = 0; i < bytes.length; i += PIECE_BYTES, k++) entries[`${prefix}:${k}`] = bytes.slice(i, i + PIECE_BYTES);
    const keys = Object.keys(entries);
    for (let i = 0; i < keys.length; i += 64) await this.storage.put(Object.fromEntries(keys.slice(i, i + 64).map(key => [key, entries[key]])));
    await this.storage.put(prefix + ':meta', { pieces: keys.length, size: bytes.length });
  }
  async getBytes(prefix) {
    const meta = await this.storage.get(prefix + ':meta'); if (!meta) return null;
    const out = new Uint8Array(meta.size); let offset = 0;
    for (let k = 0; k < meta.pieces; k++) { const piece = await this.storage.get(`${prefix}:${k}`); out.set(piece, offset); offset += piece.length; }
    return out;
  }
  async deletePrefix(prefix) {
    while (true) {
      const keys = [...(await this.storage.list({ prefix, limit: 128 })).keys()];
      if (!keys.length) return;
      await this.storage.delete(keys);
    }
  }
  async dispatch(job) {
    const response = await fetch(`https://api.github.com/repos/${this.env.GITHUB_OWNER}/${this.env.GITHUB_REPO}/dispatches`, {
      method: 'POST', signal: AbortSignal.timeout(20000),
      headers: { Authorization: 'Bearer ' + this.env.GITHUB_TOKEN, Accept: 'application/vnd.github+json', 'Content-Type': 'application/json', 'User-Agent': 'Prompter-Captions', 'X-GitHub-Api-Version': '2022-11-28' },
      body: JSON.stringify({ event_type: 'caption-job', client_payload: { job_id: job.job_id } }) });
    if (!response.ok) throw new Error('Dispatch failed');
  }
  async finish(job, patch) {
    // Terminal state: drop the media now, keep the small record for an hour.
    await this.deletePrefix('src'); await this.storage.delete('private');
    const next = { ...job, ...patch, expires: Date.now() + KEEP_MS };
    await this.storage.put('job', next); await this.storage.setAlarm(next.expires);
    return next;
  }
  status(job) {
    const { private: _, ...visible } = job;
    return visible;
  }

  async fetch(request) {
    const action = new URL(request.url).pathname.slice(1), method = request.method;
    if (action === 'create') {
      const input = await request.json(), now = Date.now(), link = input.source_type === 'link';
      const job = { job_id: input.id, source_type: input.source_type, name: input.name, size: input.size || 0, chunk_count: input.chunk_count || 0,
        settings: input.settings, status: link ? 'fetching' : 'uploading', stage: link ? 'fetching' : 'uploading', progress: 0,
        message: link ? 'Waiting for a processor to fetch your video…' : 'Uploading your video…', preview: null, frame: false,
        created: now, deadline: now + (link ? LINK_WINDOW_MS : UPLOAD_WINDOW_MS) };
      await this.storage.put({ job, private: { token: input.token, source_url: input.source_url || null } });
      await this.storage.setAlarm(job.deadline);
      if (link) {
        try { await this.dispatch(job); }
        catch { await this.finish(job, { status: 'error', message: 'Could not start the processor. Please try again.' }); return reply({ error: 'Could not start the processor. Please try again.' }, 502); }
      }
      return reply({ ok: true });
    }

    const job = await this.storage.get('job');
    if (!job || (job.expires && job.expires < Date.now())) return reply({ error: 'This job has expired or was not found. Files are deleted an hour after they are ready.' }, 404);
    const secret = await this.storage.get('private');
    const runner = request.headers.get('X-Runner') === 'yes';
    const owner = !runner && secret && request.headers.get('X-Token') === secret.token;

    // --- public reads (the job ID is the unguessable capability) ---
    if (action === 'status') {
      const result = job.status === 'done' ? await readLarge(this.storage, 'result') : null;
      return reply({ ...this.status(job), files: result ? Object.keys(result.files) : [] });
    }
    if (action === 'frame' && method === 'GET') {
      const frame = await this.storage.get('frame');
      return frame ? new Response(frame, { headers: { 'Content-Type': 'image/jpeg' } }) : reply({ error: 'No preview yet.' }, 404);
    }
    if (action === 'video') {
      if (job.status !== 'done' || !job.video) return reply({ error: 'The video is not ready.' }, 404);
      const storage = this.storage, chunks = job.video.chunks;
      let index = 0;
      const body = new ReadableStream({
        async pull(controller) {
          if (index >= chunks) { controller.close(); return; }
          const meta = await storage.get(`out${index}:meta`);
          if (!meta) { controller.error(new Error('Video expired.')); return; }
          for (let k = 0; k < meta.pieces; k++) controller.enqueue(await storage.get(`out${index}:${k}`));
          index++;
        } });
      const name = job.video.name.replace(/[^A-Za-z0-9._-]/g, '_');
      return new Response(body, { headers: { 'Content-Type': 'video/mp4', 'Content-Length': String(job.video.size), 'Content-Disposition': `attachment; filename="${name}"` } });
    }
    if (action.startsWith('files/')) {
      const name = action.slice(6), result = job.status === 'done' ? await readLarge(this.storage, 'result') : null;
      if (!FILES.has(name) || !result?.files?.[name]) return reply({ error: 'File not found.' }, 404);
      return new Response(result.files[name], { headers: { 'Content-Type': 'text/plain; charset=utf-8', 'Content-Disposition': `attachment; filename="${name}"` } });
    }

    // --- the browser that created the job ---
    if (!runner) {
      if (!owner) return reply({ error: 'This job belongs to another session.' }, 403);
      if (action.startsWith('source/')) {
        if (job.status !== 'uploading') return reply({ error: 'This upload is already complete.' }, 409);
        const index = Number(action.slice(7));
        if (!Number.isInteger(index) || index < 0 || index >= job.chunk_count) return reply({ error: 'Invalid chunk.' }, 400);
        const bytes = new Uint8Array(await request.arrayBuffer());
        const expected = index === job.chunk_count - 1 ? job.size - index * CHUNK_BYTES : CHUNK_BYTES;
        if (bytes.length !== expected) return reply({ error: 'This part of the upload has the wrong size. Please retry.' }, 400);
        await this.putBytes('src' + index, bytes);
        return reply({ ok: true });
      }
      if (action === 'start') {
        const settings = validSettings((await request.json().catch(() => ({}))).settings) || job.settings;
        if (!settings) return reply({ error: 'Choose your languages, design and position.' }, 400);
        if (!ACTIVE.has(job.status)) return reply(this.status(job));
        if (job.status === 'uploading') {
          const metas = await this.storage.get(Array.from({ length: job.chunk_count }, (_, i) => `src${i}:meta`));
          if (metas.size !== job.chunk_count) return reply({ error: 'The upload is incomplete. Keep this tab open and retry.' }, 409);
          const next = { ...job, settings, status: 'queued', stage: 'fetching', message: 'Upload complete. Waiting for a processor…', progress: 0, deadline: Date.now() + RUN_WINDOW_MS };
          await this.storage.put('job', next); await this.storage.setAlarm(next.deadline);
          try { await this.dispatch(next); }
          catch { return reply(this.status(await this.finish(next, { status: 'error', message: 'Could not start the processor. Please try again.' })), 502); }
          return reply(this.status(next), 202);
        }
        // Link jobs: the runner is already fetching or waiting; it picks the settings up.
        const next = { ...job, settings, status: job.status === 'awaiting_settings' ? 'queued' : job.status,
          message: job.status === 'awaiting_settings' ? 'Starting…' : job.message, deadline: Date.now() + RUN_WINDOW_MS };
        await this.storage.put('job', next); await this.storage.setAlarm(next.deadline);
        return reply(this.status(next), 202);
      }
      if (action === 'cancel') return reply(this.status(await this.finish(job, { status: 'cancelled', message: FAILURES.cancelled })));
      return reply({ error: 'Not found.' }, 404);
    }

    // --- the runner ---
    if (action === 'manifest')
      return reply({ status: job.status, source_type: job.source_type, source_url: secret?.source_url || null, chunk_count: job.chunk_count, size: job.size, name: job.name, settings: job.settings });
    if (!ACTIVE.has(job.status)) return reply({ error: 'This job has finished.' }, 409);
    if (action.startsWith('source/')) {
      const bytes = await this.getBytes('src' + Number(action.slice(7)));
      return bytes ? new Response(bytes, { headers: { 'Content-Type': 'application/octet-stream' } }) : reply({ error: 'Chunk not found.' }, 404);
    }
    if (action === 'frame') {
      const bytes = new Uint8Array(await request.arrayBuffer());
      if (bytes.length > 2000000 || bytes[0] !== 0xff || bytes[1] !== 0xd8) return reply({ error: 'Invalid preview.' }, 400);
      await this.storage.put('frame', bytes); await this.storage.put('job', { ...job, frame: true });
      return reply({ ok: true });
    }
    if (action === 'quota') return this.env.AI_JOBS.get(this.env.AI_JOBS.idFromName('quota')).fetch('https://ai.internal/reserve', { method: 'POST', body: '{}' });
    if (action === 'progress') {
      const value = await request.json();
      if (!STAGES.has(value.stage) || !Number.isFinite(value.progress) || value.progress < 0 || value.progress > 1) return reply({ error: 'Invalid progress.' }, 400);
      const preview = value.preview && Number.isInteger(value.preview.width) && Number.isInteger(value.preview.height) && Number.isFinite(value.preview.duration)
        ? { width: value.preview.width, height: value.preview.height, duration: value.preview.duration } : job.preview;
      const waiting = value.stage === 'awaiting_settings' && !job.settings;
      await this.storage.put('job', { ...job, preview, stage: value.stage, progress: value.progress, message: String(value.message || '').slice(0, 160),
        status: value.stage === 'fetching' ? (job.status === 'queued' ? 'running' : job.status) : waiting ? 'awaiting_settings' : 'running' });
      return reply({ ok: true });
    }
    if (action.startsWith('output/')) {
      const index = Number(action.slice(7));
      if (!Number.isInteger(index) || index < 0 || index > 200) return reply({ error: 'Invalid chunk.' }, 400);
      const bytes = new Uint8Array(await request.arrayBuffer());
      if (!bytes.length || bytes.length > CHUNK_BYTES) return reply({ error: 'Invalid chunk.' }, 400);
      await this.putBytes('out' + index, bytes);
      return reply({ ok: true });
    }
    if (action === 'result') {
      const result = await request.json(), video = result.video || {};
      const valid = c => c && typeof c.text === 'string' && c.text.length <= 10000 && Number.isFinite(c.start) && Number.isFinite(c.end) && c.start >= 0 && c.end > c.start;
      if (!Array.isArray(result.cues) || !result.cues.length || result.cues.length > 20000 || !result.cues.every(valid) ||
        !Array.isArray(result.translated_cues) || !result.translated_cues.every(valid) ||
        !result.files || Object.entries(result.files).some(([key, text]) => !FILES.has(key) || typeof text !== 'string' || text.length > 1500000) ||
        typeof video.name !== 'string' || !Number.isInteger(video.size) || !Number.isInteger(video.chunks) || video.chunks < 1 || video.chunks > 200)
        return reply({ error: 'Invalid result.' }, 400);
      let stored = 0;
      for (let i = 0; i < video.chunks; i++) { const meta = await this.storage.get(`out${i}:meta`); if (!meta) return reply({ error: 'Video upload is incomplete.' }, 409); stored += meta.size; }
      if (stored !== video.size) return reply({ error: 'Video upload is incomplete.' }, 409);
      await writeLarge(this.storage, 'result', { files: result.files, timing_quality: result.timing_quality === 'approximate' ? 'approximate' : 'word' });
      await this.finish(job, { status: 'done', stage: 'done', progress: 1, message: 'Your subtitled video is ready.', timing_quality: result.timing_quality === 'approximate' ? 'approximate' : 'word',
        video: { name: video.name.slice(0, 120), size: video.size, chunks: video.chunks } });
      return reply({ ok: true });
    }
    if (action === 'fail') {
      const value = await request.json().catch(() => ({}));
      await this.deletePrefix('out');
      await this.finish(job, { status: 'error', stage: 'error', message: FAILURES[value.code] || FAILURES.processing });
      return reply({ ok: true });
    }
    return reply({ error: 'Not found.' }, 404);
  }

  async alarm() {
    const job = await this.storage.get('job');
    if (!job || (job.expires && job.expires <= Date.now())) { await this.storage.deleteAll(); return; }
    if (ACTIVE.has(job.status)) {
      await this.deletePrefix('out');
      await this.finish(job, { status: 'error', stage: 'error', message: job.status === 'uploading' ? 'The upload did not finish in time. Please try again.'
        : job.status === 'awaiting_settings' ? FAILURES.settings_timeout : 'Processing took too long and was stopped. Please try again.' });
      return;
    }
    await this.storage.setAlarm(job.expires || Date.now() + KEEP_MS);
  }
}
