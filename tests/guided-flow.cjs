// Guided home page: video -> settings with a live subtitle preview -> processing -> download.
// The relay is mocked; real media is generated with ffmpeg.
const http = require('http');
const fs = require('fs/promises');
const path = require('path');
const assert = require('assert/strict');
const { spawnSync } = require('child_process');
const { chromium, expect } = require('@playwright/test');

const root = path.resolve(__dirname, '../docs');
const base = 'http://127.0.0.1:8769';
const RELAY = 'https://yt-actions-relay.yt-actions-relay.workers.dev/captions';
const media = path.resolve(__dirname, '../.wrangler/test-media');
const UPLOAD_ID = '11111111-1111-4111-8111-111111111111', LINK_ID = '22222222-2222-4222-8222-222222222222';

const server = http.createServer(async (req, res) => {
  let file = path.resolve(root, '.' + decodeURIComponent(new URL(req.url, base).pathname));
  if (file !== root && !file.startsWith(root + path.sep)) return res.writeHead(403).end();
  try {
    if ((await fs.stat(file)).isDirectory()) file = path.join(file, 'index.html');
    const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml' }[path.extname(file)] || 'application/octet-stream';
    res.writeHead(200, { 'Content-Type': mime }); res.end(await fs.readFile(file));
  } catch { res.writeHead(404).end(); }
});

function ffmpeg(args) {
  const run = spawnSync('ffmpeg', ['-hide_banner', '-loglevel', 'error', '-y', ...args]);
  if (run.status !== 0) throw new Error('ffmpeg failed: ' + run.stderr);
}

(async () => {
  await fs.mkdir(media, { recursive: true });
  const video = path.join(media, 'guided-vertical.webm'), frame = path.join(media, 'guided-frame.jpg');
  ffmpeg(['-f', 'lavfi', '-i', 'testsrc=size=360x640:rate=15', '-f', 'lavfi', '-i', 'sine=frequency=440', '-t', '3', '-c:v', 'libvpx', '-b:v', '300k', '-c:a', 'libopus', video]);
  ffmpeg(['-f', 'lavfi', '-i', 'testsrc=size=1280x720', '-frames:v', '1', frame]);
  const videoSize = (await fs.stat(video)).size, CHUNK = 20000;

  await new Promise(resolve => server.listen(8769, '127.0.0.1', resolve));
  let browser;
  try { browser = await chromium.launch({ headless: true }); }
  catch { browser = await chromium.launch({ channel: 'msedge', headless: true }); }
  try {
    const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, acceptDownloads: true });
    const page = await context.newPage(), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await context.route('https://fonts.**/**', route => route.abort());
    await context.route('https://www.googletagmanager.com/**', route => route.abort());
    await context.route('https://pagead2.googlesyndication.com/**', route => route.abort());

    // ---- mocked relay ----
    const state = { created: [], chunks: new Map(), started: [], cancelled: [], polls: { [UPLOAD_ID]: 0, [LINK_ID]: 0 }, linkStarted: false };
    const doneState = (id, name, size, files) => ({ job_id: id, source_type: id === LINK_ID ? 'link' : 'upload', status: 'done', stage: 'done', progress: 1,
      message: 'Your subtitled video is ready.', frame: true, preview: null, timing_quality: id === LINK_ID ? 'approximate' : 'word',
      video: { name, size, chunks: 1 }, files, expires: Date.now() + 3600000, settings: {} });
    await context.route(RELAY + '/**', async route => {
      const request = route.request(), url = new URL(request.url()), p = url.pathname.replace('/captions', ''), method = request.method();
      if (p === '/config') return route.fulfill({ json: { available: true, chunk_bytes: CHUNK, max_bytes: 262144000, max_seconds: 1200, keep_minutes: 60 } });
      if (p === '/jobs' && method === 'POST') {
        const body = request.postDataJSON(); state.created.push(body);
        if (body.source === 'upload') return route.fulfill({ status: 201, json: { job_id: UPLOAD_ID, token: 'upload-token', chunk_bytes: CHUNK, chunk_count: Math.ceil(body.size / CHUNK) } });
        return route.fulfill({ status: 201, json: { job_id: LINK_ID, token: 'link-token', chunk_bytes: CHUNK, chunk_count: 0 } });
      }
      let m = p.match(/^\/jobs\/([^/]+)\/source\/(\d+)$/);
      if (m && method === 'PUT') {
        assert.equal(request.headers().authorization, 'Bearer upload-token');
        state.chunks.set(Number(m[2]), request.postDataBuffer().length);
        return route.fulfill({ json: { ok: true } });
      }
      m = p.match(/^\/jobs\/([^/]+)\/start$/);
      if (m) {
        const token = m[1] === UPLOAD_ID ? 'upload-token' : 'link-token';
        assert.equal(request.headers().authorization, 'Bearer ' + token);
        if (m[1] === UPLOAD_ID) assert.equal(state.chunks.size, Math.ceil(videoSize / CHUNK), 'all chunks uploaded before start');
        state.started.push({ id: m[1], ...request.postDataJSON() });
        if (m[1] === LINK_ID) state.linkStarted = true;
        return route.fulfill({ status: 202, json: { status: 'queued' } });
      }
      m = p.match(/^\/jobs\/([^/]+)\/cancel$/);
      if (m) { state.cancelled.push(m[1]); return route.fulfill({ json: { status: 'cancelled' } }); }
      m = p.match(/^\/jobs\/([^/]+)\/frame$/);
      if (m) return route.fulfill({ path: frame, contentType: 'image/jpeg' });
      m = p.match(/^\/jobs\/([^/]+)$/);
      if (m && m[1] === UPLOAD_ID) {
        const n = ++state.polls[UPLOAD_ID];
        if (n === 1 || state.hold) return route.fulfill({ json: { job_id: UPLOAD_ID, source_type: 'upload', status: 'running', stage: 'transcribing', progress: 0.3, message: 'Transcribed 1 of 2 minutes of audio.', settings: {} } });
        if (n === 2) return route.fulfill({ json: { job_id: UPLOAD_ID, source_type: 'upload', status: 'running', stage: 'rendering', progress: 0.8, message: 'Adding subtitles to your video: 40%.', settings: {} } });
        return route.fulfill({ json: doneState(UPLOAD_ID, 'guided-vertical-subtitled-ur.mp4', 4404019, ['subtitles.srt', 'translated.srt', 'transcript.txt']) });
      }
      if (m && m[1] === LINK_ID) {
        const n = ++state.polls[LINK_ID];
        if (!state.linkStarted) {
          if (n === 1) return route.fulfill({ json: { job_id: LINK_ID, source_type: 'link', status: 'fetching', stage: 'fetching', progress: 0.02, frame: false, settings: null } });
          return route.fulfill({ json: { job_id: LINK_ID, source_type: 'link', status: 'awaiting_settings', stage: 'awaiting_settings', progress: 0.08, frame: true, preview: { width: 1280, height: 720, duration: 30 }, settings: null } });
        }
        return route.fulfill({ json: doneState(LINK_ID, 'video-subtitled-fr.mp4', 2100000, ['subtitles.srt']) });
      }
      if (/^\/jobs\/[^/]+\/video$/.test(p)) return route.fulfill({ body: 'mp4-bytes', headers: { 'Content-Type': 'video/mp4', 'Content-Disposition': 'attachment; filename="guided-vertical-subtitled-ur.mp4"' } });
      return route.fulfill({ status: 404, json: { error: 'Not found.' } });
    });

    // ---- 1. inputs first, with a live preview ----
    await page.goto(base + '/');
    await expect(page.locator('#g-start')).toBeDisabled();
    const spoken = await page.locator('#g-spoken option').evaluateAll(options => options.map(o => o.value));
    assert.ok(!spoken.includes('auto') && !spoken.includes(''), 'no automatic spoken language');
    assert.ok(spoken.includes('en') && spoken.includes('ur'));
    await page.locator('#g-spoken').selectOption('en');
    await expect(page.locator('#g-sample')).toHaveText('This is how your subtitles will look.');
    const targets = await page.locator('#g-target option').evaluateAll(options => options.map(o => o.value));
    assert.ok(!targets.includes('ur') && targets.includes('ar') && targets.includes(''), 'only languages Riva translates are offered');
    await page.locator('#g-spoken').selectOption('ur');
    await expect(page.locator('#g-target')).toHaveValue('');
    assert.ok(await page.locator('#g-target option[value="ar"]').evaluate(o => o.disabled), 'Riva cannot translate from Urdu');
    await expect(page.locator('#g-sample')).toHaveText('آپ کے سب ٹائٹلز ایسے نظر آئیں گے۔');
    await page.locator('#g-spoken').selectOption('en');
    await page.locator('#g-target').selectOption('ar');
    await expect(page.locator('#g-sample')).toHaveText('هكذا ستظهر الترجمة على الفيديو.');
    await page.locator('#g-target').selectOption('ja');
    await expect(page.locator('#g-sample')).toHaveText('字幕はこのように表示されます。');
    await page.locator('#g-target').selectOption('ar');
    await page.locator('input[name="g-style"][value="bold"]').check({ force: true });
    await page.locator('input[name="g-position"][value="top"]').check({ force: true });
    await expect(page.locator('#g-stage')).toHaveAttribute('data-style', 'bold');
    await expect(page.locator('#g-stage')).toHaveAttribute('data-position', 'top');
    const fontSize = () => page.locator('#g-sample').evaluate(n => parseFloat(getComputedStyle(n).fontSize));
    const before = await fontSize();
    await page.locator('#g-size').fill('130');
    await expect(page.locator('#g-size-value')).toHaveText('130%');
    assert.ok(Math.abs(await fontSize() / before - 1.3) < 0.02, 'slider scales the preview text');
    console.log('PASS languages without auto, per-language sample subtitle, design, position and size preview');

    await page.locator('#g-file').setInputFiles(video);
    await expect(page.locator('#g-video')).toBeVisible();
    await expect(page.locator('#g-file-name')).toHaveText('guided-vertical.webm');
    await expect(page.locator('#g-file-meta')).toContainText('3s');
    const ratio = await page.locator('#g-stage').evaluate(n => parseFloat(getComputedStyle(n).getPropertyValue('--ratio')));
    assert.ok(Math.abs(ratio - 360 / 640) < 0.01, 'preview takes the vertical video shape, got ' + ratio);
    await expect(page.locator('#g-start')).toBeEnabled();
    // The sample caption sits inside the stage, near the top for "top".
    const [stageBox, captionBox] = await Promise.all([page.locator('#g-stage').boundingBox(), page.locator('#g-sample').boundingBox()]);
    assert.ok(captionBox.y > stageBox.y && captionBox.y < stageBox.y + stageBox.height * 0.3, 'top caption is near the top of the frame');
    assert.ok(captionBox.x >= stageBox.x - 1 && captionBox.x + captionBox.width <= stageBox.x + stageBox.width + 1, 'caption stays inside the frame');
    await page.screenshot({ path: path.join(media, 'guided-desktop-ready.png'), fullPage: true });
    console.log('PASS first-frame video preview in the video\'s own shape with the sample subtitle overlaid');

    // ---- 2. upload, process, download ----
    await page.locator('#g-start').click();
    await expect(page.locator('#g-progress')).toBeVisible();
    await expect(page.locator('#g-settings')).toBeHidden();
    await expect(page.locator('#g-stages [data-stage=rendering]')).toHaveClass(/active/, { timeout: 15000 });
    await expect(page.locator('#g-message')).toContainText('Adding subtitles');
    await expect(page.locator('#g-result')).toBeVisible({ timeout: 15000 });
    assert.deepEqual(state.created[0], { source: 'upload', size: videoSize, name: 'guided-vertical.webm', settings: { language: 'en', translate_to: 'ar', style: 'bold', position: 'top', size: 1.3 } });
    assert.equal([...state.chunks.values()].reduce((a, b) => a + b, 0), videoSize);
    assert.deepEqual(state.started[0].settings, { language: 'en', translate_to: 'ar', style: 'bold', position: 'top', size: 1.3 });
    await expect(page.locator('#g-progress-title')).toHaveText('Your video is ready');
    await expect(page.locator('#g-download')).toHaveAttribute('href', `${RELAY}/jobs/${UPLOAD_ID}/video`);
    await expect(page.locator('#g-video-meta')).toContainText('guided-vertical-subtitled-ur.mp4, 4.2 MB');
    await expect(page.locator('#g-files a')).toHaveCount(3);
    await expect(page.locator('#g-expiry')).toContainText('Files are deleted at');
    assert.ok(page.url().includes('caption_job=' + UPLOAD_ID));
    const downloadPromise = page.waitForEvent('download');
    await page.locator('#g-download').click();
    assert.equal((await downloadPromise).suggestedFilename(), 'guided-vertical-subtitled-ur.mp4');
    await page.screenshot({ path: path.join(media, 'guided-desktop-done.png'), fullPage: true });
    console.log('PASS chunked upload, start with chosen settings, stage progress, and a one-click video download');

    // A reload brings the finished result back from the shareable link.
    await page.reload();
    await expect(page.locator('#g-result')).toBeVisible({ timeout: 10000 });
    await expect(page.locator('#g-video-meta')).toContainText('guided-vertical-subtitled-ur.mp4');
    console.log('PASS result restored after reload');

    // ---- 3. a video link: preview frame first, then start ----
    await page.locator('#g-again').click();
    await expect(page.locator('#g-settings')).toBeVisible();
    await page.locator('#g-tab-link').click();
    await page.locator('#g-url').fill('https://youtu.be/blocked');
    await page.locator('#g-load').click();
    await expect(page.locator('#g-source-status')).toContainText('YouTube is not supported');
    assert.equal(state.created.length, 1);
    await page.locator('#g-url').fill('https://www.facebook.com/watch/?v=123456789');
    await page.locator('#g-load').click();
    await expect(page.locator('#g-frame')).toBeVisible({ timeout: 15000 });
    assert.deepEqual(state.created[1], { source: 'link', url: 'https://www.facebook.com/watch/?v=123456789' });
    const linkRatio = await page.locator('#g-stage').evaluate(n => parseFloat(getComputedStyle(n).getPropertyValue('--ratio')));
    assert.ok(Math.abs(linkRatio - 16 / 9) < 0.01, 'link preview is landscape, got ' + linkRatio);
    await expect(page.locator('#g-source-status')).toContainText('Preview ready');
    await page.locator('#g-target').selectOption('');
    await page.locator('#g-spoken').selectOption('fr');
    await expect(page.locator('#g-sample')).toHaveText('Voici à quoi ressembleront vos sous-titres.');
    await page.locator('input[name="g-style"][value="boxed"]').check({ force: true });
    await page.locator('input[name="g-position"][value="middle"]').check({ force: true });
    await expect(page.locator('#g-size-value')).toHaveText('130%');  // remembered from last time
    await page.locator('#g-size-reset').click();
    await expect(page.locator('#g-size-value')).toHaveText('100%');
    await page.locator('#g-start').click();
    await expect(page.locator('#g-result')).toBeVisible({ timeout: 15000 });
    assert.deepEqual(state.started[1].settings, { language: 'fr', translate_to: null, style: 'boxed', position: 'middle', size: 1 });
    await expect(page.locator('#g-video-meta')).toContainText('Timing is approximate');
    await expect(page.locator('#g-stages [data-stage=translating]')).toHaveClass(/skipped/);
    console.log('PASS video link fetch with a server preview frame, settings applied at start, no translation step');

    // ---- 4. cancel while running ----
    await page.locator('#g-again').click();
    await page.locator('#g-tab-upload').click();
    state.hold = true;  // keep it running
    state.chunks.clear();
    await page.locator('#g-file').setInputFiles(video);  // the reload above forgot the file, as it should
    await page.locator('#g-start').click();
    await expect(page.locator('#g-cancel')).toBeVisible();
    await expect(page.locator('#g-stages [data-stage=transcribing]')).toHaveClass(/active/, { timeout: 15000 });
    await page.locator('#g-cancel').click();
    await expect(page.locator('#g-progress-title')).toHaveText('Stopped');
    assert.ok(state.cancelled.includes(UPLOAD_ID));
    await expect(page.locator('#g-again')).toBeVisible();
    console.log('PASS cancel deletes the job and lets you start again');

    // ---- 5. mobile layout ----
    await page.locator('#g-again').click();
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: path.join(media, 'guided-mobile.png'), fullPage: true });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'no horizontal scroll on mobile');
    assert.deepEqual(errors, []);
    console.log('PASS mobile layout and zero browser script errors');
  } finally {
    await browser.close(); server.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
