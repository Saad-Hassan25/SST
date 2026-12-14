/* Media downloader: several links run as independent tasks, each with its own download. */
const { chromium, expect } = require('@playwright/test');
const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs/promises');
const path = require('node:path');
const root = path.resolve(__dirname, '../docs');
const RELAY = 'https://yt-actions-relay.yt-actions-relay.workers.dev';
const IDS = ['aaaaaaaa-1111-4111-8111-111111111111', 'bbbbbbbb-2222-4222-8222-222222222222', 'cccccccc-3333-4333-8333-333333333333'];
const asset = name => `https://github.com/Saad-Hassan25/SST/releases/download/job-x/${name}`;
const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, 'http://localhost');
  let file = path.resolve(root, '.' + decodeURIComponent(url.pathname));
  if (file !== root && !file.startsWith(root + path.sep)) { res.writeHead(403).end(); return; }
  try {
    if ((await fs.stat(file)).isDirectory()) file = path.join(file, 'index.html');
    const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml' }[path.extname(file)] || 'application/octet-stream';
    res.writeHead(200, { 'Content-Type': mime }); res.end(await fs.readFile(file));
  } catch { res.writeHead(404).end(); }
});

(async () => {
  await new Promise(resolve => server.listen(8768, '127.0.0.1', resolve));
  let browser;
  try { browser = await chromium.launch({ headless: true }); }
  catch { browser = await chromium.launch({ channel: 'msedge', headless: true }); }
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 1100 } });
    const page = await context.newPage();
    const errors = []; page.on('pageerror', error => errors.push(error.message));
    await context.route('https://fonts.**/**', route => route.abort());
    await context.route('https://www.googletagmanager.com/**', route => route.abort());
    // Turnstile stand-in: renders, then answers every execute() with a fresh token.
    await context.route('https://challenges.cloudflare.com/**', route => route.fulfill({ contentType: 'text/javascript', body: `
      window.turnstile = { render(_, options) { window.__ts = options; return 1; },
        execute() { setTimeout(() => window.__ts.callback('token-' + Math.random()), 5); }, reset() {} };
      (function ready() { window.onTurnstileLoad ? window.onTurnstileLoad() : setTimeout(ready, 5); })();` }));

    const triggers = [], polls = new Map();
    await context.route(RELAY + '/**', async route => {
      const request = route.request(), url = new URL(request.url());
      if (url.pathname === '/trigger') {
        const body = request.postDataJSON(); triggers.push(body);
        return route.fulfill({ json: { job_id: IDS[triggers.length - 1], mode: body.mode, notify: !!body.notify } });
      }
      if (url.pathname === '/status') {
        const id = url.searchParams.get('job_id'), n = (polls.get(id) || 0) + 1; polls.set(id, n);
        if (id === IDS[0]) return route.fulfill({ json: n === 1 ? { status: 'running', stage: 'downloading', mode: 'download' }
          : { status: 'done', mode: 'download', files: [{ name: 'Foldable_Stool.mp4', size: 5300000, url: asset('Foldable_Stool.mp4') }] } });
        if (id === IDS[1]) return route.fulfill({ json: { status: 'error', mode: 'download', message: 'This video is private, so it can\'t be downloaded.' } });
        if (id === IDS[2]) return route.fulfill({ json: { status: 'done', mode: 'transcribe', transcript: 'Hello there.',
          files: [{ name: 'Clip.txt', size: 12, url: asset('Clip.txt') }, { name: 'Clip.srt', size: 40, url: asset('Clip.srt') }] } });
      }
      throw new Error('Unexpected relay request: ' + url.pathname);
    });

    await page.clock.install();
    await page.goto('http://127.0.0.1:8768/download.html');
    await expect(page.locator('#tasks')).toBeHidden();
    await expect(page.locator('#jobname')).toBeVisible();   // name no longer hidden behind email

    // Three links back to back; the form frees up after each one.
    await page.locator('#url').fill('https://www.facebook.com/reel/111');
    await page.locator('#jobname').fill('Foldable Stool');
    await page.locator('#submit').click();
    await expect(page.locator('#form-msg')).toContainText('Paste another link');
    await expect(page.locator('#url')).toHaveValue('');
    await expect(page.locator('#jobname')).toHaveValue('');
    await expect(page.locator('#submit')).toBeEnabled();

    await page.locator('#url').fill('https://www.facebook.com/watch/?v=222');
    await page.locator('#quality').selectOption('480p');
    await page.locator('#submit').click();
    await expect(page.locator('.task')).toHaveCount(2);

    await page.locator('#mode-transcribe').click();
    await page.locator('#url').fill('https://vimeo.com/333');
    await page.locator('#jobname').fill('Clip');
    await page.locator('#notify').check();
    await page.locator('#email').fill('someone@example.com');
    await page.locator('#submit').click();
    await expect(page.locator('.task')).toHaveCount(3);
    await expect(page.locator('#tasks-counts')).toHaveText('3 running');
    assert.equal(triggers[0].name, 'Foldable Stool');
    assert.equal(triggers[0].quality, '720p');
    assert.equal(triggers[1].name, undefined, 'an empty name is not sent; the runner uses the title');
    assert.equal(triggers[1].quality, '480p');
    assert.equal(triggers[2].mode, 'transcribe');
    assert.equal(triggers[2].notify, true);
    assert.equal(new Set(triggers.map(t => t.turnstileToken)).size, 3, 'each task gets its own verification token');
    console.log('PASS three links started back to back with names, quality and email');

    const task = id => page.locator(`.task[data-id="${id}"]`);
    await page.clock.runFor(3000);
    await expect(task(IDS[0])).toContainText('Downloading media.');
    await expect(task(IDS[0]).locator('.task-badge')).toHaveText('Running');
    await expect(task(IDS[1])).toContainText('This video is private');
    await expect(task(IDS[2])).toContainText('Transcript ready');
    await expect(task(IDS[2]).getByRole('link', { name: 'Plain .srt' })).toHaveAttribute('href', asset('Clip.srt'));
    await expect(page.locator('#tasks-counts')).toHaveText('1 running · 1 ready · 1 failed');
    console.log('PASS each task tracks its own status');

    await page.clock.runFor(16000);
    const download = task(IDS[0]).getByRole('link', { name: 'Download' });
    await expect(download).toHaveAttribute('href', asset('Foldable_Stool.mp4'));
    await expect(task(IDS[0])).toContainText('Foldable_Stool.mp4 · 5.3 MB');
    await expect(page.locator('#tasks-counts')).toHaveText('2 ready · 1 failed');
    const finishedPolls = polls.get(IDS[1]);
    await page.clock.runFor(60000);
    assert.equal(polls.get(IDS[1]), finishedPolls, 'finished tasks stop polling');
    console.log('PASS finished downloads get a download button and stop polling');

    await page.locator('.panel').screenshot({ path: path.resolve(__dirname, '../.wrangler/test-media/downloader-tasks.png') });

    // The list survives a reload; no email address is stored.
    assert.ok(!(await page.evaluate(() => localStorage.getItem('prompter_download_tasks'))).includes('someone@example.com'));
    await page.reload();
    await expect(page.locator('.task')).toHaveCount(3);
    await expect(task(IDS[0]).getByRole('link', { name: 'Download' })).toBeVisible();
    await task(IDS[1]).getByRole('button', { name: 'Remove this task' }).click();
    await expect(page.locator('.task')).toHaveCount(2);
    await page.locator('#clear-finished').click();
    await expect(page.locator('#tasks')).toBeHidden();
    console.log('PASS tasks persist across reloads and can be cleared');

    // A shared ?job= link joins the list.
    await page.goto('http://127.0.0.1:8768/download.html?job=' + IDS[0]);
    await page.clock.runFor(3000);
    await expect(page.locator('#shared-banner')).toBeVisible();
    await expect(task(IDS[0]).getByRole('link', { name: 'Download' })).toBeVisible();
    console.log('PASS shared job links open as a task');

    assert.deepEqual(errors, []);
    console.log('PASS no browser script errors');
  } finally {
    await browser.close(); server.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
