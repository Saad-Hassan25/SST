"""Guided caption job, run on a GitHub Actions runner.

source video (uploaded to private relay storage, or a public link fetched here)
  -> preview frame posted back -> wait for the user's settings
  -> transcribe -> translate -> burn subtitles -> upload the MP4 to private storage.

Only the private job ID appears in Actions logs: no URL, file name, transcript or
setting is printed.
"""
import io
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import wave

from media_job import ASR, exports, split_segment, translate_cues, words_to_cues

RELAY = 'https://yt-actions-relay.yt-actions-relay.workers.dev/captions/jobs/'
AGENT = 'Prompter-Caption-Processor/1.0'
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}', re.I)
MAX_SECONDS = 1200
SETTINGS_WAIT = 20 * 60
OUTPUT_CHUNK = 8 * 1024 * 1024
MAX_LONG_SIDE = 1920          # larger sources are scaled down for a reasonable render time
CJK = {'zh', 'zh-tw', 'ja', 'ko'}
STYLES = {'classic', 'bold', 'boxed', 'yellow'}
POSITIONS = {'bottom', 'middle', 'top'}


class JobError(Exception):
    """A failure with a user-facing code the relay maps to a message."""
    def __init__(self, code):
        super().__init__(code)
        self.code = code


# --- subtitle rendering -------------------------------------------------------------
# Sizes are fractions of the video's shorter side, so landscape and vertical videos
# get the same visual weight. The page preview uses the same numbers.
DESIGNS = {
    #           size   bold  text colour   outline  shadow  border style
    'classic': (0.060, 0, '&H00FFFFFF', 0.0040, 0.0015, 1),
    'bold':    (0.072, 1, '&H00FFFFFF', 0.0060, 0.0,    1),
    'boxed':   (0.055, 0, '&H00FFFFFF', 0.0120, 0.0,    3),
    'yellow':  (0.062, 1, '&H0000E5FF', 0.0045, 0.0015, 1),
}
ALIGNMENT = {'bottom': 2, 'middle': 5, 'top': 8}


def ass_time(seconds):
    cs = max(0, round(seconds * 100))
    hours, cs = divmod(cs, 360000)
    minutes, cs = divmod(cs, 6000)
    secs, cs = divmod(cs, 100)
    return f'{hours}:{minutes:02}:{secs:02}.{cs:02}'


def ass_text(text):
    # Plain text only: strip anything libass would read as an override or escape.
    text = re.sub(r'[{}\\]', '', text)
    text = ''.join(c for c in text if c == '\n' or ord(c) >= 32)
    return '\\N'.join(line.strip() for line in text.strip().split('\n') if line.strip())


def build_ass(cues, width, height, design, position, scale=1.0):
    size, bold, colour, outline, shadow, border = DESIGNS[design]
    unit = min(width, height) * scale  # the size slider scales text, outline and shadow together
    box = border == 3
    outline_colour = '&H60000000' if box else '&H00000000'
    margin_v = 0 if position == 'middle' else round(height * 0.06)
    margin_h = round(width * 0.06)
    style = ','.join(str(v) for v in [
        'Default', 'Noto Sans', round(unit * size), colour, colour, outline_colour, '&H80000000',
        -1 if bold else 0, 0, 0, 0, 100, 100, 0, 0, border, round(unit * outline, 1), round(unit * shadow, 1),
        ALIGNMENT[position], margin_h, margin_h, margin_v, 1])
    lines = [
        '[Script Info]', 'ScriptType: v4.00+', f'PlayResX: {width}', f'PlayResY: {height}',
        'WrapStyle: 0', 'ScaledBorderAndShadow: yes', '',
        '[V4+ Styles]',
        'Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, '
        'Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, '
        'MarginV, Encoding',
        'Style: ' + style, '',
        '[Events]', 'Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text']
    for cue in cues:
        text = ass_text(cue['text'])
        if text:
            lines.append(f'Dialogue: 0,{ass_time(cue["start"])},{ass_time(cue["end"])},Default,,0,0,0,,{text}')
    return '\n'.join(lines) + '\n'


def render_size(width, height):
    """Even output dimensions, with the long side capped at MAX_LONG_SIDE."""
    scale = min(1.0, MAX_LONG_SIDE / max(width, height))
    return max(2, int(width * scale) // 2 * 2), max(2, int(height * scale) // 2 * 2)


# --- media probing -------------------------------------------------------------------
def probe(path):
    """Duration and displayed (rotation-corrected) size of a video file."""
    try:
        raw = subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(path)],
                             capture_output=True, check=True, timeout=60).stdout
        data = json.loads(raw)
        duration = float(data['format']['duration'])
    except Exception:
        raise JobError('source_unreadable') from None
    if not math.isfinite(duration) or duration <= 0:
        raise JobError('source_unreadable')
    if duration > MAX_SECONDS + 1:
        raise JobError('source_limit')
    video = next((s for s in data['streams'] if s.get('codec_type') == 'video'), None)
    if not video or not video.get('width') or not video.get('height'):
        raise JobError('not_video')
    if not any(s.get('codec_type') == 'audio' for s in data['streams']):
        raise JobError('no_audio')
    width, height = int(video['width']), int(video['height'])
    rotation = 0
    for item in video.get('side_data_list') or []:
        if 'rotation' in item:
            rotation = int(float(item['rotation']))
    rotation = rotation or int(float((video.get('tags') or {}).get('rotate', 0) or 0))
    if abs(rotation) % 180 == 90:
        width, height = height, width
    return duration, width, height


def preview_frame(source, duration, target):
    """A JPEG of the frame at one second (the very first frame is often black)."""
    at = min(1.0, duration / 10)
    subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-ss', f'{at:.2f}', '-i', str(source), '-frames:v', '1',
                    '-vf', "scale='min(960,iw)':-2", '-q:v', '4', str(target)], capture_output=True, check=True, timeout=120)
    return target.read_bytes()


def extract_audio(source, target):
    subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', str(source), '-vn', '-ar', '16000', '-ac', '1',
                    '-c:a', 'pcm_s16le', str(target)], capture_output=True, check=True, timeout=600)


# --- relay ---------------------------------------------------------------------------
class Relay:
    def __init__(self, job_id):
        self.base = RELAY + job_id
        self.key = os.environ['WHISPER_BRIDGE_KEY']

    def _open(self, path, data=None, content_type=None, method=None, timeout=60):
        headers = {'Authorization': 'Bearer ' + self.key, 'User-Agent': AGENT}
        if content_type:
            headers['Content-Type'] = content_type
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        for attempt in range(4):
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    return response.read()
            except urllib.error.HTTPError as error:
                if error.code < 500 or attempt == 3:
                    raise
            except (urllib.error.URLError, TimeoutError):
                if attempt == 3:
                    raise
            time.sleep(2 * (attempt + 1))

    def get(self, path):
        return json.loads(self._open(path))

    def get_bytes(self, path):
        return self._open(path, timeout=180)

    def post(self, path, value):
        return json.loads(self._open(path, json.dumps(value).encode(), 'application/json', 'POST'))

    def put_bytes(self, path, data, content_type='application/octet-stream'):
        return json.loads(self._open(path, data, content_type, 'PUT', timeout=180))

    def progress(self, stage, progress, message, **extra):
        try:
            self.post('/progress', {'stage': stage, 'progress': round(min(max(progress, 0), 1), 4), 'message': message, **extra})
        except urllib.error.HTTPError as error:
            if error.code in (404, 409):  # cancelled, timed out or expired: stop working on it
                raise JobError('cancelled') from None
            print('Progress update failed; continuing.', file=sys.stderr)
        except Exception:
            print('Progress update failed; continuing.', file=sys.stderr)

    def reserve(self):
        while True:
            wait = self.post('/quota', {}).get('wait', 0)
            if not wait:
                return
            time.sleep(min(60, max(1, wait / 1000)))

    def nvidia(self, url, data, content_type='application/json', timeout_seconds=240):
        self.reserve()
        deadline = time.monotonic() + timeout_seconds
        key = os.environ['NVIDIA_API_KEY']
        request = urllib.request.Request(url, data=data, headers={'Authorization': 'Bearer ' + key, 'Content-Type': content_type, 'User-Agent': AGENT})
        while True:
            with urllib.request.urlopen(request, timeout=max(1, deadline - time.monotonic())) as response:
                value = json.load(response)
                if response.status != 202:
                    return value
                request_id = response.headers.get('nvcf-reqid') or value.get('reqId')
            if not re.fullmatch(r'[0-9a-f-]{36}', request_id or '', re.I) or time.monotonic() + 3 >= deadline:
                raise ValueError('Invalid or timed-out NVIDIA job.')
            time.sleep(3)
            request = urllib.request.Request('https://api.nvcf.nvidia.com/v2/nvcf/pexec/status/' + request_id,
                                             headers={'Authorization': 'Bearer ' + key, 'User-Agent': AGENT})

    def chat(self, model, messages):
        payload = {'model': model, 'messages': messages, 'temperature': 0, 'max_tokens': 4096, 'stream': False}
        if model.startswith('nvidia/nemotron-3'):
            payload['chat_template_kwargs'] = {'enable_thinking': False}
        elif model == 'deepseek-ai/deepseek-v4.1-flash':
            payload['chat_template_kwargs'] = {'thinking': False}
        timeout = 60 if model == 'nvidia/riva-translate-4b-instruct-v2' else 120 if model == 'deepseek-ai/deepseek-v4.1-flash' else 240
        return self.nvidia('https://integrate.api.nvidia.com/v1/chat/completions', json.dumps(payload).encode(), timeout_seconds=timeout)['choices'][0]['message']['content']


# --- transcription -------------------------------------------------------------------
def transcribe(audio_path, language, relay, report):
    """Timed cues for a 16 kHz mono WAV. English uses Parakeet word timing, other
    languages NVIDIA-hosted Whisper in 8-second blocks (approximate timing)."""
    cues, approximate = [], False
    whisper = language != 'en'
    with wave.open(str(audio_path), 'rb') as stream:
        total = stream.getnframes() / 16000
        sections = max(1, math.ceil(total / 60))
        for index in range(sections):
            stream.setpos(min(stream.getnframes(), index * 60 * 16000))
            frames = stream.readframes(60 * 16000)
            if not frames:
                break
            offset = index * 60
            duration = len(frames) / 2 / 16000
            if whisper:
                for seconds in range(0, max(1, math.ceil(duration)), 8):
                    piece = frames[seconds * 32000:(seconds + 8) * 32000]
                    if not piece:
                        break
                    relay.reserve()
                    run = subprocess.run([sys.executable, str(Path(__file__).with_name('whisper.py')), language],
                                         input=piece, capture_output=True, timeout=180)
                    value = json.loads(run.stdout or b'{}')
                    if run.returncode or value.get('error') or 'text' not in value:
                        raise JobError('speech_failed')
                    if not value['text'].strip():
                        continue
                    start = offset + seconds
                    if value.get('words'):
                        cues.extend({**c, 'start': c['start'] + start, 'end': c['end'] + start} for c in words_to_cues(value['words']))
                    else:
                        approximate = True
                        cues.extend(split_segment(value['text'], start, offset + min(duration, seconds + 8)))
            else:
                buffer = io.BytesIO()
                with wave.open(buffer, 'wb') as chunk:
                    chunk.setnchannels(1)
                    chunk.setsampwidth(2)
                    chunk.setframerate(16000)
                    chunk.writeframes(frames)
                boundary = 'PrompterCaptionBoundary'
                body = (f'--{boundary}\r\nContent-Disposition: form-data; name="language"\r\n\r\nen-US\r\n'
                        f'--{boundary}\r\nContent-Disposition: form-data; name="word_time_offsets"\r\n\r\nTrue\r\n'
                        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
                        'Content-Type: audio/wav\r\n\r\n').encode() + buffer.getvalue() + f'\r\n--{boundary}--\r\n'.encode()
                try:
                    value = relay.nvidia(ASR, body, 'multipart/form-data; boundary=' + boundary)
                except Exception:
                    raise JobError('speech_failed') from None
                words = [{'text': w['word'], 'start': w['start'] / 1000 + offset, 'end': w['end'] / 1000 + offset} for w in value.get('words', [])]
                cues.extend(words_to_cues(words))
            report(index + 1, sections)
    cues = [c for c in cues if c['text'].strip() and c['end'] > c['start']]
    cues.sort(key=lambda c: c['start'])
    return cues, approximate


# --- rendering -----------------------------------------------------------------------
def render(source, ass_path, size, output, duration, report):
    width, height = size
    command = ['ffmpeg', '-v', 'error', '-nostdin', '-y', '-i', str(source),
               '-vf', f'scale={width}:{height},ass={ass_path.name}', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23',
               '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '160k', '-movflags', '+faststart',
               '-progress', 'pipe:1', '-nostats', str(output)]
    process = subprocess.Popen(command, cwd=ass_path.parent, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    last = 0.0
    try:
        for line in process.stdout:
            if line.startswith('out_time_us=') and line.strip()[12:].isdigit():
                done = int(line.strip()[12:]) / 1e6 / duration
                if time.monotonic() - last > 5:
                    last = time.monotonic()
                    report(min(done, 1))
        if process.wait(timeout=3600) != 0:
            raise JobError('render_failed')
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()


def install_cjk_fonts():
    """Chinese, Japanese and Korean glyphs are not in fonts-noto-core."""
    return subprocess.Popen(['sudo', 'apt-get', 'install', '-y', '-qq', 'fonts-noto-cjk'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def output_name(manifest, settings):
    stem = re.sub(r'\.[A-Za-z0-9]{1,5}$', '', manifest.get('name') or '') or 'video'
    stem = re.sub(r'[^A-Za-z0-9._-]+', '_', stem).strip('._-')[:40] or 'video'
    language = settings.get('translate_to') or settings['language']
    return f'{stem}-subtitled-{language}.mp4'


# --- the job -------------------------------------------------------------------------
def wait_for_settings(relay):
    started = time.monotonic()
    while time.monotonic() - started < SETTINGS_WAIT:
        manifest = relay.get('/manifest')
        if manifest.get('status') in ('cancelled', 'error'):
            raise JobError('cancelled')
        if manifest.get('settings'):
            return manifest
        time.sleep(3)
    raise JobError('settings_timeout')


def run(job_id, work):
    relay = Relay(job_id)
    manifest = relay.get('/manifest')
    if manifest.get('status') in ('cancelled', 'error'):
        raise JobError('cancelled')

    quick = None
    if manifest['source_type'] == 'link':
        from link_video import VideoSourceError, download_link, stream_frame
        relay.progress('fetching', 0.02, 'Getting a preview…')
        try:
            # One frame read straight from the stream, so the preview does not wait for the whole download.
            quick = stream_frame(manifest['source_url'], work / 'quick.jpg')
        except VideoSourceError as error:
            raise JobError(error.code) from None
        if quick:
            relay.put_bytes('/frame', quick['frame'], 'image/jpeg')
            relay.progress('fetching', 0.05, 'Preview ready. Downloading the full video…', preview=quick['preview'])
        try:
            source, _ = download_link(manifest['source_url'], work / 'input', audio=False)
        except VideoSourceError as error:
            raise JobError(error.code) from None
    else:
        relay.progress('fetching', 0.02, 'Receiving your video…')
        source = work / 'source.media'
        with open(source, 'wb') as handle:
            for index in range(manifest['chunk_count']):
                handle.write(relay.get_bytes(f'/source/{index}'))
        if source.stat().st_size != manifest['size']:
            raise JobError('source_incomplete')

    duration, width, height = probe(source)
    if not quick:
        relay.put_bytes('/frame', preview_frame(source, duration, work / 'frame.jpg'), 'image/jpeg')
    preview = {'width': width, 'height': height, 'duration': round(duration, 2)}

    settings = manifest.get('settings')
    if not settings:
        relay.progress('awaiting_settings', 0.08, 'Preview ready. Choose your languages and style, then start.', preview=preview)
        settings = wait_for_settings(relay)['settings']
    if settings['language'] not in LANGUAGE_CODES or (settings.get('translate_to') and settings['translate_to'] not in LANGUAGE_CODES) \
            or settings['style'] not in STYLES or settings['position'] not in POSITIONS \
            or not 0.6 <= float(settings.get('size') or 1) <= 1.6:
        raise JobError('processing')
    target = settings.get('translate_to') or settings['language']
    fonts = install_cjk_fonts() if (target in CJK or settings['language'] in CJK) else None

    relay.progress('transcribing', 0.1, 'Extracting the audio…', preview=preview)
    audio = work / 'audio.wav'
    extract_audio(source, audio)
    cues, approximate = transcribe(audio, settings['language'], relay,
                                   lambda done, total: relay.progress('transcribing', 0.1 + 0.45 * done / total, f'Transcribed {done} of {total} minutes of audio.'))
    if not cues:
        raise JobError('no_speech')

    translated = []
    if settings.get('translate_to') and settings['translate_to'] != settings['language']:
        relay.progress('translating', 0.56, 'Translating your subtitles…')
        try:
            translated = translate_cues(cues, settings['language'], settings['translate_to'], relay.chat,
                                        lambda done, total: relay.progress('translating', 0.56 + 0.14 * done / total, f'Translated {done} of {total} subtitles.'))
        except ValueError:
            raise JobError('translation_failed') from None

    if fonts:
        fonts.wait(timeout=600)
    size = render_size(width, height)
    ass = work / 'captions.ass'
    ass.write_text(build_ass(translated or cues, *size, settings['style'], settings['position'], float(settings.get('size') or 1)), encoding='utf-8')
    relay.progress('rendering', 0.7, 'Adding subtitles to your video…')
    output = work / 'subtitled.mp4'
    render(source, ass, size, output, duration,
           lambda done: relay.progress('rendering', 0.7 + 0.25 * done, f'Adding subtitles to your video: {round(done * 100)}%.'))

    relay.progress('saving', 0.96, 'Saving your video…')
    total = output.stat().st_size
    chunks = max(1, math.ceil(total / OUTPUT_CHUNK))
    with open(output, 'rb') as handle:
        for index in range(chunks):
            relay.put_bytes(f'/output/{index}', handle.read(OUTPUT_CHUNK))
    relay.post('/result', {
        'cues': cues, 'translated_cues': translated, 'files': exports(cues, translated),
        'timing_quality': 'approximate' if approximate else 'word',
        'video': {'name': output_name(manifest, settings), 'size': total, 'chunks': chunks},
    })


LANGUAGE_CODES = set('en ar ur hi es es-us fr de it pt pt-br ru zh zh-tw ja ko nl sv da fi no pl tr vi th id ms cs ro uk el hu bg hr sk sl et lv lt fa'.split())


def main():
    job_id = os.environ.get('CAPTION_JOB_ID', '')
    if not UUID.fullmatch(job_id):
        raise SystemExit('Invalid job ID.')
    workspace = tempfile.TemporaryDirectory(prefix='prompter-caption-')
    try:
        run(job_id, Path(workspace.name))
        print('Caption job finished. Source video removed from relay storage.')
    except Exception as error:
        code = error.code if isinstance(error, JobError) else 'processing'
        print(f'Caption job failed ({code}, {type(error).__name__}). No media or settings were logged.', file=sys.stderr)
        try:
            Relay(job_id).post('/fail', {'code': code})
        except Exception:
            print('Could not report the failure to the relay.', file=sys.stderr)
        sys.exit(1)
    finally:
        workspace.cleanup()


if __name__ == '__main__':
    main()
