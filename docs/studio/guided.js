/* Guided subtitle flow: video -> languages, design and position (with preview) -> processing -> download. */
(function () {
  const $ = id => document.getElementById(id);
  const cfg = window.PROMPTER_CONFIG;
  const API = cfg.proxyUrl.replace(/\/ai$/, '') + '/captions';
  const MAX_BYTES = 250 * 1024 * 1024, MAX_SECONDS = 1200, PARALLEL = 3, POLL_MS = 3000;
  const STORE = 'prompter_caption_job', PREFS = 'prompter_caption_prefs';

  // One short sentence per language for the preview.
  const SAMPLES = {
    en: 'This is how your subtitles will look.', ar: 'هكذا ستظهر الترجمة على الفيديو.', ur: 'آپ کے سب ٹائٹلز ایسے نظر آئیں گے۔',
    hi: 'आपके सबटाइटल ऐसे दिखेंगे।', es: 'Así se verán tus subtítulos.', 'es-us': 'Así se verán tus subtítulos.',
    fr: 'Voici à quoi ressembleront vos sous-titres.', de: 'So werden deine Untertitel aussehen.', it: 'Ecco come appariranno i tuoi sottotitoli.',
    pt: 'É assim que as suas legendas vão ficar.', 'pt-br': 'É assim que suas legendas vão ficar.', ru: 'Так будут выглядеть ваши субтитры.',
    zh: '这就是你的字幕效果。', 'zh-tw': '這就是你的字幕效果。', ja: '字幕はこのように表示されます。', ko: '자막은 이렇게 표시됩니다.',
    nl: 'Zo zien je ondertitels eruit.', sv: 'Så här kommer dina undertexter att se ut.', da: 'Sådan kommer dine undertekster til at se ud.',
    fi: 'Tältä tekstityksesi näyttävät.', no: 'Slik vil undertekstene dine se ut.', pl: 'Tak będą wyglądać Twoje napisy.',
    tr: 'Altyazılarınız böyle görünecek.', vi: 'Phụ đề của bạn sẽ trông như thế này.', th: 'คำบรรยายของคุณจะมีลักษณะแบบนี้',
    id: 'Beginilah tampilan subtitel Anda.', ms: 'Beginilah rupa sari kata anda.', cs: 'Takto budou vypadat vaše titulky.',
    ro: 'Așa vor arăta subtitrările tale.', uk: 'Так виглядатимуть ваші субтитри.', el: 'Έτσι θα φαίνονται οι υπότιτλοί σας.',
    hu: 'Így fognak kinézni a feliratok.', bg: 'Ето как ще изглеждат вашите субтитри.', hr: 'Ovako će izgledati vaši titlovi.',
    sk: 'Takto budú vyzerať vaše titulky.', sl: 'Tako bodo videti vaši podnapisi.', et: 'Nii näevad sinu subtiitrid välja.',
    lv: 'Šādi izskatīsies jūsu subtitri.', lt: 'Taip atrodys jūsų subtitrai.', fa: 'زیرنویس‌های شما این‌گونه نمایش داده می‌شوند.'
  };

  let mode = 'upload', file = null, fileURL = null, ready = false, available = true;
  let job = null;            // { id, token, source, started }
  let pollTimer = null, tickTimer = null, uploading = false, startedAt = 0, frameShownFor = null;

  /* ---- helpers ---- */
  async function api(path, options = {}) {
    let response;
    try { response = await fetch(API + path, options); }
    catch { throw new Error('Could not reach the service. Check your connection and try again.'); }
    let value = {}; try { value = await response.json(); } catch {}
    if (!response.ok) throw Object.assign(new Error(value.error || 'The request could not be completed.'), { status: response.status });
    return value;
  }
  const auth = () => ({ Authorization: 'Bearer ' + job.token });
  const fmtMB = bytes => (bytes / 1024 / 1024).toFixed(bytes < 10 * 1024 * 1024 ? 1 : 0) + ' MB';
  const fmtTime = s => { s = Math.round(s); const m = Math.floor(s / 60); return m ? `${m}m ${String(s % 60).padStart(2, '0')}s` : `${s}s`; };
  function saveJob() { try { job ? localStorage.setItem(STORE, JSON.stringify(job)) : localStorage.removeItem(STORE); } catch {} }
  function setURL(id) { const url = new URL(location.href); id ? url.searchParams.set('caption_job', id) : url.searchParams.delete('caption_job'); history.replaceState(null, '', url); }
  function sourceStatus(text, error = false) { const n = $('g-source-status'); n.textContent = text; n.classList.toggle('error', error); n.classList.toggle('hidden', !text); }

  /* ---- languages, design, position ---- */
  // Translation is done by NVIDIA Riva, which translates between these languages.
  const TRANSLATABLE = new Set('en ar bg cs da de el es es-us et fi fr hi hr hu id it ja ko lt lv nl no pl pt pt-br ro ru sk sl sv th tr uk vi zh zh-tw'.split(' '));
  for (const [code, name] of cfg.languages) {
    if (code === 'auto') continue;
    $('g-spoken').append(new Option(name, code));
    if (TRANSLATABLE.has(code)) $('g-target').append(new Option(name, code));
  }
  $('g-target').prepend(new Option('Same as spoken (no translation)', ''));
  function syncTargets() {
    // A spoken language Riva cannot translate from can only be subtitled as spoken.
    const can = TRANSLATABLE.has($('g-spoken').value);
    for (const option of $('g-target').options) option.disabled = !can && option.value !== '';
    if (!can) $('g-target').value = '';
  }
  const radio = name => document.querySelector(`input[name="${name}"]:checked`).value;
  function settings() {
    const language = $('g-spoken').value, target = $('g-target').value;
    return { language, translate_to: target && target !== language ? target : null, style: radio('g-style'), position: radio('g-position'),
      size: Number($('g-size').value) / 100 };
  }
  try {
    const prefs = JSON.parse(localStorage.getItem(PREFS) || 'null');
    if (prefs) {
      if ([...$('g-spoken').options].some(o => o.value === prefs.language)) $('g-spoken').value = prefs.language;
      if ([...$('g-target').options].some(o => o.value === (prefs.target || ''))) $('g-target').value = prefs.target || '';
      document.querySelector(`input[name="g-style"][value="${prefs.style}"]`)?.click();
      document.querySelector(`input[name="g-position"][value="${prefs.position}"]`)?.click();
      if (Number.isFinite(prefs.size) && prefs.size >= 0.6 && prefs.size <= 1.6) $('g-size').value = String(Math.round(prefs.size * 20) * 5);
    }
  } catch {}
  function updatePreview() {
    syncTargets();
    const s = settings(), stage = $('g-stage');
    stage.dataset.style = s.style; stage.dataset.position = s.position;
    stage.style.setProperty('--s', String(s.size)); $('g-size-value').textContent = Math.round(s.size * 100) + '%';
    $('g-sample').textContent = SAMPLES[s.translate_to || s.language] || SAMPLES.en;
    try { localStorage.setItem(PREFS, JSON.stringify({ language: s.language, target: $('g-target').value, style: s.style, position: s.position, size: s.size })); } catch {}
  }
  for (const node of document.querySelectorAll('#g-settings select, #g-settings input')) node.addEventListener('change', updatePreview);
  $('g-size').addEventListener('input', updatePreview);
  $('g-size-reset').addEventListener('click', () => { $('g-size').value = '100'; updatePreview(); });
  new ResizeObserver(([entry]) => {
    const { width, height } = entry.contentRect;
    $('g-stage').style.setProperty('--u', Math.min(width, height) + 'px');
  }).observe($('g-stage'));
  function setRatio(width, height) { if (width > 0 && height > 0) $('g-stage').style.setProperty('--ratio', String(width / height)); }
  function showEmpty(text, loading = false) {
    $('g-empty').classList.remove('hidden'); $('g-empty').classList.toggle('loading', loading); $('g-empty-text').textContent = text;
    $('g-video').classList.add('hidden'); $('g-frame').classList.add('hidden');
  }

  /* ---- step indicator and enabling ---- */
  function setStep(step) {
    const order = ['source', 'settings', 'process', 'done'], index = order.indexOf(step);
    for (const li of $('g-steps').children) {
      const i = order.indexOf(li.dataset.step);
      li.classList.toggle('current', i === index); li.classList.toggle('complete', i < index || step === 'done');
    }
  }
  function refreshStart() {
    const note = $('g-start-note');
    if (!available) { $('g-start').disabled = true; return; }
    if (mode === 'upload') {
      ready = !!file;
      note.textContent = file ? 'Your video is uploaded when you start. Files are deleted an hour after the video is ready.' : 'Add a video to begin.';
    } else {
      ready = !!(job && job.source === 'link' && !job.started);
      note.textContent = ready ? 'You can start now; processing begins as soon as the video is fetched.' : 'Paste a link and load the preview to begin.';
    }
    $('g-start').disabled = !ready || uploading;
    setStep(ready ? 'settings' : 'source');
  }
  function lock(locked) {
    for (const node of document.querySelectorAll('#g-source button, #g-source input, #g-settings select, #g-settings input, #g-settings button:not(#g-start)')) node.disabled = locked;
  }

  /* ---- source: upload ---- */
  function chooseMode(next) {
    if (next === mode) return;
    mode = next;
    $('g-tab-upload').setAttribute('aria-pressed', String(mode === 'upload'));
    $('g-tab-link').setAttribute('aria-pressed', String(mode === 'link'));
    $('g-upload-pane').classList.toggle('hidden', mode !== 'upload');
    $('g-link-pane').classList.toggle('hidden', mode !== 'link');
    sourceStatus('');
    if (mode === 'upload') { if (job?.source === 'link' && !job.started) discardJob(); file ? showFile() : showEmpty('Your video preview appears here'); }
    else { $('g-video').pause(); if (!(job?.source === 'link')) showEmpty('Your video preview appears here'); }
    refreshStart();
  }
  $('g-tab-upload').addEventListener('click', () => chooseMode('upload'));
  $('g-tab-link').addEventListener('click', () => chooseMode('link'));

  function useFile(value) {
    if (!value) return;
    if (!/^video\//.test(value.type) && !/\.(mp4|mov|webm|mkv|m4v|avi)$/i.test(value.name)) { sourceStatus('Choose a video file, such as MP4, MOV or WEBM.', true); return; }
    if (value.size > MAX_BYTES) { sourceStatus('This video is larger than 250 MB. Choose a smaller file.', true); return; }
    file = value; sourceStatus('');
    if (fileURL) URL.revokeObjectURL(fileURL);
    fileURL = URL.createObjectURL(file);
    $('g-file-name').textContent = file.name; $('g-file-meta').textContent = fmtMB(file.size);
    $('g-drop').classList.add('hidden'); $('g-file-info').classList.remove('hidden');
    showFile(); refreshStart();
  }
  function showFile() {
    const video = $('g-video');
    showEmpty('Loading preview…', true);
    video.src = fileURL;
  }
  $('g-video').addEventListener('loadedmetadata', () => {
    const video = $('g-video');
    if (video.duration > MAX_SECONDS + 1) {
      sourceStatus('This video is longer than 20 minutes. Choose a shorter one.', true); file = null; resetFile(); return;
    }
    setRatio(video.videoWidth, video.videoHeight);
    $('g-file-meta').textContent = `${fmtMB(file.size)}, ${fmtTime(video.duration)}`;
    video.currentTime = Math.min(1, video.duration / 10);
  });
  $('g-video').addEventListener('seeked', () => {
    if (mode !== 'upload' || !file) return;
    $('g-empty').classList.add('hidden'); $('g-video').classList.remove('hidden');
  });
  $('g-video').addEventListener('error', () => {
    if (mode === 'upload' && file) showEmpty('This browser cannot preview this format, but it can still be processed.');
  });
  function resetFile() {
    $('g-file').value = ''; $('g-drop').classList.remove('hidden'); $('g-file-info').classList.add('hidden');
    $('g-video').removeAttribute('src'); showEmpty('Your video preview appears here'); refreshStart();
  }
  $('g-file').addEventListener('change', event => useFile(event.target.files[0]));
  $('g-file-change').addEventListener('click', () => $('g-file').click());
  for (const type of ['dragenter', 'dragover']) $('g-drop').addEventListener(type, event => { event.preventDefault(); $('g-drop').classList.add('drag'); });
  for (const type of ['dragleave', 'drop']) $('g-drop').addEventListener(type, event => {
    event.preventDefault(); $('g-drop').classList.remove('drag');
    if (type === 'drop') useFile(event.dataTransfer.files[0]);
  });

  /* ---- source: link ---- */
  function linkURL() {
    let url;
    try { url = new URL($('g-url').value.trim()); } catch { throw new Error('Paste a full link starting with https://'); }
    if (!['http:', 'https:'].includes(url.protocol)) throw new Error('Use an http or https link.');
    if (['youtube.com', 'youtu.be', 'youtube-nocookie.com'].some(h => url.hostname === h || url.hostname.endsWith('.' + h)))
      throw new Error('YouTube is not supported. Download the video and upload the file instead.');
    return url.href;
  }
  $('g-load').addEventListener('click', async () => {
    let url;
    try { url = linkURL(); } catch (error) { sourceStatus(error.message, true); return; }
    if (job && !job.started) await discardJob();
    $('g-load').disabled = true; sourceStatus('Starting…');
    try {
      const created = await api('/jobs', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ source: 'link', url }) });
      job = { id: created.job_id, token: created.token, source: 'link', started: false, url };
      saveJob(); setURL(job.id); frameShownFor = null;
      showEmpty('Getting a preview. This usually takes 20 to 40 seconds…', true);
      sourceStatus('Getting a preview of your video. Choose your languages and style meanwhile.');
      poll();
    } catch (error) { sourceStatus(error.message, true); }
    finally { $('g-load').disabled = false; refreshStart(); }
  });
  $('g-url').addEventListener('keydown', event => { if (event.key === 'Enter') { event.preventDefault(); $('g-load').click(); } });

  async function discardJob() {
    const old = job; job = null; saveJob(); setURL(null); clearTimeout(pollTimer);
    if (old?.token) { try { await api(`/jobs/${old.id}/cancel`, { method: 'POST', headers: { Authorization: 'Bearer ' + old.token } }); } catch {} }
  }

  /* ---- start ---- */
  $('g-start').addEventListener('click', async () => {
    if (!ready) return;
    const chosen = settings();
    lock(true); $('g-start').disabled = true;
    showProgress();
    try {
      if (mode === 'upload') await uploadAndStart(chosen);
      else {
        await api(`/jobs/${job.id}/start`, { method: 'POST', headers: { ...auth(), 'Content-Type': 'application/json' }, body: JSON.stringify({ settings: chosen }) });
        job.started = true; saveJob();
      }
      poll();
    } catch (error) {
      uploading = false;
      progressError(error.message);
    }
  });

  async function uploadAndStart(chosen) {
    const created = await api('/jobs', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source: 'upload', size: file.size, name: file.name, settings: chosen }) });
    job = { id: created.job_id, token: created.token, source: 'upload', started: false };
    saveJob(); setURL(job.id);
    uploading = true;
    const size = created.chunk_bytes, total = created.chunk_count;
    let next = 0, sent = 0;
    const sendOne = async index => {
      const body = file.slice(index * size, Math.min(file.size, (index + 1) * size));
      for (let attempt = 0; ; attempt++) {
        try {
          await api(`/jobs/${job.id}/source/${index}`, { method: 'PUT', headers: { ...auth(), 'Content-Type': 'application/octet-stream' }, body });
          break;
        } catch (error) {
          if (attempt >= 3 || (error.status && error.status < 500 && error.status !== 429)) throw error;
          await new Promise(resolve => setTimeout(resolve, 1500 * (attempt + 1)));
        }
      }
      sent += body.size;
      renderProgress({ stage: 'uploading', progress: sent / file.size, message: `Uploading your video: ${Math.round(sent / file.size * 100)}% (${fmtMB(sent)} of ${fmtMB(file.size)}). Keep this tab open.` });
    };
    renderProgress({ stage: 'uploading', progress: 0, message: 'Uploading your video. Keep this tab open.' });
    await Promise.all(Array.from({ length: Math.min(PARALLEL, total) }, async () => { while (next < total) await sendOne(next++); }));
    await api(`/jobs/${job.id}/start`, { method: 'POST', headers: { ...auth(), 'Content-Type': 'application/json' }, body: JSON.stringify({ settings: chosen }) });
    uploading = false; job.started = true; saveJob();
    renderProgress({ stage: 'fetching', progress: 0, message: 'Upload complete. You can close this tab and reopen this page later; the result is kept for an hour.' });
  }
  window.addEventListener('beforeunload', event => { if (uploading) { event.preventDefault(); event.returnValue = ''; } });

  /* ---- progress ---- */
  function showProgress() {
    $('g-settings').classList.add('hidden'); $('g-progress').classList.remove('hidden');
    $('g-result').classList.add('hidden'); $('g-again').classList.add('hidden'); $('g-cancel').classList.remove('hidden');
    $('g-message').classList.remove('error'); $('g-progress-title').textContent = 'Creating your video';
    $('g-stages').querySelector('[data-stage=source]').textContent = (job?.source || mode) === 'link' ? 'Fetch video' : 'Upload video';
    $('g-stages').querySelector('[data-stage=translating]').classList.toggle('skipped', !settings().translate_to);
    startedAt = Date.now(); clearInterval(tickTimer);
    tickTimer = setInterval(() => { $('g-elapsed').textContent = 'Elapsed ' + fmtTime((Date.now() - startedAt) / 1000); }, 1000);
    setStep('process');
    $('g-progress').scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  }
  const STAGE_OF = { uploading: 'source', fetching: 'source', awaiting_settings: 'source', queued: 'source', transcribing: 'transcribing',
    translating: 'translating', rendering: 'rendering', saving: 'rendering', done: 'done' };
  function renderProgress(state) {
    const order = ['source', 'transcribing', 'translating', 'rendering', 'done'], current = STAGE_OF[state.stage] || 'source';
    for (const li of $('g-stages').children) {
      const i = order.indexOf(li.dataset.stage), c = order.indexOf(current);
      li.classList.toggle('complete', i < c || current === 'done'); li.classList.toggle('active', i === c && current !== 'done'); li.classList.remove('failed');
    }
    $('g-bar').value = state.progress || 0;
    if (state.message) $('g-message').textContent = state.message;
  }
  function progressError(message) {
    clearInterval(tickTimer);
    $('g-progress').classList.remove('hidden'); $('g-settings').classList.add('hidden');
    $('g-progress-title').textContent = 'Something went wrong';
    $('g-message').textContent = message; $('g-message').classList.add('error');
    $('g-stages').querySelector('li.active')?.classList.add('failed');
    $('g-cancel').classList.add('hidden'); $('g-again').classList.remove('hidden'); $('g-again').textContent = 'Try again';
    lock(false);
  }
  function showResult(state) {
    clearInterval(tickTimer); renderProgress({ ...state, stage: 'done', progress: 1 });
    setStep('done');
    $('g-progress-title').textContent = 'Your video is ready';
    $('g-download').href = `${API}/jobs/${state.job_id}/video`;
    $('g-video-meta').textContent = `${state.video.name}, ${fmtMB(state.video.size)}` + (state.timing_quality === 'approximate' ? '. Timing is approximate for this language; check it before publishing.' : '');
    const labels = { 'subtitles.srt': 'Subtitles SRT', 'subtitles.vtt': 'Subtitles VTT', 'transcript.txt': 'Transcript TXT',
      'translated.srt': 'Translated SRT', 'translated.vtt': 'Translated VTT', 'translation.txt': 'Translation TXT' };
    $('g-files').replaceChildren(...(state.files || []).filter(name => labels[name]).map(name => {
      const a = document.createElement('a'); a.href = `${API}/jobs/${state.job_id}/files/${name}`; a.textContent = '↓ ' + labels[name]; return a;
    }));
    $('g-expiry').textContent = 'Files are deleted at ' + new Date(state.expires).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) + '. Download them before then.';
    $('g-result').classList.remove('hidden'); $('g-cancel').classList.add('hidden');
    $('g-again').classList.remove('hidden'); $('g-again').textContent = 'Subtitle another video';
  }

  /* ---- polling ---- */
  async function poll() {
    clearTimeout(pollTimer);
    if (!job) return;
    let state;
    try { state = await api(`/jobs/${job.id}`); }
    catch (error) {
      if (error.status === 404) { const started = job.started; job = null; saveJob(); setURL(null); started ? progressError(error.message) : sourceStatus(error.message, true); refreshStart(); return; }
      pollTimer = setTimeout(poll, POLL_MS * 2); return;
    }
    if (!job) return;
    // Link preview, whether or not the user has started yet.
    if (state.source_type === 'link' && state.frame && frameShownFor !== job.id) {
      frameShownFor = job.id;
      if (state.preview) setRatio(state.preview.width, state.preview.height);
      $('g-frame').onload = () => {
        if (!state.preview) setRatio($('g-frame').naturalWidth, $('g-frame').naturalHeight);
        $('g-empty').classList.add('hidden'); $('g-frame').classList.remove('hidden');
      };
      $('g-frame').src = `${API}/jobs/${job.id}/frame`;
      if (!job.started) sourceStatus('Preview ready. Check the subtitle style, then start.');
    }
    if (state.status === 'done') { job.started = true; saveJob(); showProgressIfHidden(); showResult(state); return; }
    if (state.status === 'error' || state.status === 'cancelled') {
      const started = job.started; job = null; saveJob();
      if (started || state.settings) { showProgressIfHidden(); progressError(state.message); }
      else { sourceStatus(state.message, true); showEmpty('Your video preview appears here'); refreshStart(); }
      return;
    }
    if (job.started || state.settings) { job.started = true; saveJob(); showProgressIfHidden(); renderProgress(state); }
    else if (state.preview) setRatio(state.preview.width, state.preview.height);
    pollTimer = setTimeout(poll, POLL_MS);
  }
  function showProgressIfHidden() { if ($('g-progress').classList.contains('hidden')) { lock(true); showProgress(); } }

  $('g-cancel').addEventListener('click', async () => {
    if (!job) return;
    $('g-cancel').disabled = true;
    const old = job; job = null; saveJob(); uploading = false; clearTimeout(pollTimer);
    try { await api(`/jobs/${old.id}/cancel`, { method: 'POST', headers: { Authorization: 'Bearer ' + old.token } }); } catch {}
    $('g-cancel').disabled = false;
    progressError('Stopped. The video and any results were deleted.');
    $('g-progress-title').textContent = 'Stopped';
  });
  $('g-again').addEventListener('click', () => {
    clearTimeout(pollTimer); clearInterval(tickTimer); job = null; saveJob(); setURL(null); uploading = false;
    $('g-progress').classList.add('hidden'); $('g-settings').classList.remove('hidden'); lock(false);
    sourceStatus(''); frameShownFor = null;
    if (mode === 'link') { $('g-url').value = ''; showEmpty('Your video preview appears here'); }
    else if (file) showFile();
    refreshStart(); $('g-source').scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  });

  /* ---- start-up ---- */
  updatePreview(); showEmpty('Your video preview appears here'); refreshStart();
  if (['127.0.0.1', 'localhost'].includes(location.hostname))
    $('g-start-note').textContent = 'This page uses the hosted service, which only accepts requests from prompter.neuralforge.tech. Locally, use the Advanced editor.';
  api('/config').then(config => {
    if (!config.available) { available = false; $('g-start').disabled = true; $('g-start-note').textContent = 'Subtitled videos are being set up. Please try again shortly.'; }
  }).catch(() => {});

  // Resume a job from the URL (shareable for an hour) or from this browser.
  const fromURL = new URLSearchParams(location.search).get('caption_job');
  let stored = null; try { stored = JSON.parse(localStorage.getItem(STORE) || 'null'); } catch {}
  const resumeId = /^[0-9a-f-]{36}$/i.test(fromURL || '') ? fromURL : stored?.id;
  if (resumeId) {
    job = stored?.id === resumeId ? stored : { id: resumeId, token: '', source: 'upload', started: true };
    if (job.source === 'link') { chooseMode('link'); if (job.url) $('g-url').value = job.url; if (!job.started) showEmpty('Fetching your video…', true); }
    api(`/jobs/${resumeId}`).then(state => {
      if (state.status === 'uploading') {   // the file is not available after a reload
        const old = job; job = null; saveJob(); setURL(null);
        if (old.token) api(`/jobs/${old.id}/cancel`, { method: 'POST', headers: { Authorization: 'Bearer ' + old.token } }).catch(() => {});
        sourceStatus('The previous upload was interrupted. Choose the video again to start over.', true); refreshStart(); return;
      }
      setURL(resumeId); refreshStart(); poll();
    }).catch(error => { job = null; saveJob(); setURL(null); sourceStatus(error.status === 404 ? 'That video has expired. Files are kept for an hour.' : error.message, true); refreshStart(); });
  }
})();
