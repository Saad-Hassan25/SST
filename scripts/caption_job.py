"""Guided caption job, run on a GitHub Actions runner.

source video (uploaded to private relay storage, or a public link fetched here)
  -> preview frame posted back -> wait for the user's settings
  -> transcribe -> translate -> burn subtitles -> upload the MP4 to private storage.

Only the private job ID appears in Actions logs: no URL, file name, transcript or
setting is printed.
"""
from array import array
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

from media_job import ASR, RIVA_LANGS, exports, split_segment, translate_riva, words_to_cues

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
        timeout = 60 if model == 'nvidia/riva-translate-4b-instruct-v2' else 120 if model == 'thinkingmachines/inkling-2-small' else 240
        return self.nvidia('https://integrate.api.nvidia.com/v1/chat/completions', json.dumps(payload).encode(), timeout_seconds=timeout)['choices'][0]['message']['content']


# --- speech phrases ------------------------------------------------------------------
FRAME = 320                 # 20 ms at 16 kHz
MAX_PHRASE = 6.5            # seconds; longer stretches are cut at their quietest moment (a subtitle
                            # should not stay up much longer) where the audio has a real dip
HARD_PHRASE = 15.0          # beyond this, cut at the quietest moment even without a dip
MIN_GAP = 0.3               # pauses shorter than this do not end a phrase
MIN_SPEECH = 0.25           # shorter bursts are noise
PAD = 0.15                  # keep breath and word edges


def frame_levels(pcm):
    """Loudness in dB of each 20 ms frame of 16-bit mono PCM."""
    samples = array('h')
    samples.frombytes(pcm[:len(pcm) // 2 * 2])
    if sys.byteorder == 'big':
        samples.byteswap()
    levels = []
    for i in range(0, len(samples), FRAME):
        chunk = samples[i:i + FRAME]
        power = sum(x * x for x in chunk) / max(1, len(chunk))
        levels.append(10 * math.log10(power + 1))
    return levels


def speech_segments(pcm, rate=16000):
    """Where the phrases are: (start, end) seconds of speech between natural pauses.

    The threshold adapts to each recording (its own quiet and loud levels), so it works
    for a quiet interview and for loud recitation alike. Recordings without clear pauses
    fall back to even 8-second windows.
    """
    levels = frame_levels(pcm)
    step = FRAME / rate
    total = len(pcm) / 2 / rate
    if not levels:
        return []
    ordered = sorted(levels)
    floor, peak = ordered[int(len(ordered) * 0.03)], ordered[int(len(ordered) * 0.95)]
    if peak - floor < 6:
        return [(t, min(total, t + 8)) for t in range(0, max(1, math.ceil(total)), 8) if t < total]
    threshold = floor + 0.4 * (peak - floor)
    loud = [level > threshold for level in levels]
    # Close short pauses, then drop short bursts.
    gap = round(MIN_GAP / step)
    runs, start = [], None
    for i, value in enumerate(loud + [False]):
        if value and start is None:
            start = i
        elif not value and start is not None:
            runs.append([start, i]); start = None
    merged = []
    for run in runs:
        if merged and run[0] - merged[-1][1] < gap:
            merged[-1][1] = run[1]
        else:
            merged.append(run)
    merged = [r for r in merged if (r[1] - r[0]) * step >= MIN_SPEECH]

    # Loudness averaged over 200 ms, so a cut lands in a pause rather than on a consonant.
    smooth = [sum(levels[max(0, i - 5):i + 5]) / len(levels[max(0, i - 5):i + 5]) for i in range(len(levels))]

    def cut(a, b):
        if (b - a) * step <= MAX_PHRASE:
            return [(a, b)]
        edge = round(1.2 / step)
        middle = range(a + edge, b - edge)
        if not len(middle):
            return [(a, b)]
        # Cut in the middle of the longest real pause (at least 160 ms of quiet). Short
        # silences inside words (the closure of k, q, t, p) must not split a word.
        pauses, run = [], None
        for i in middle:
            if not loud[i]:
                run = [i, i + 1] if run is None else [run[0], i + 1]
            elif run:
                pauses.append(run); run = None
        if run:
            pauses.append(run)
        pauses = [r for r in pauses if (r[1] - r[0]) * step >= 0.16]
        if pauses:
            longest = max(pauses, key=lambda r: (r[1] - r[0], -min(smooth[r[0]:r[1]])))
            split = (longest[0] + longest[1]) // 2
        elif (b - a) * step > HARD_PHRASE:
            split = min(middle, key=lambda i: smooth[i])
        else:
            return [(a, b)]
        return cut(a, split) + cut(split, b)
    pieces = [piece for a, b in merged for piece in cut(a, b)]
    segments = []
    for index, (a, b) in enumerate(pieces):
        start = max(0.0, a * step - PAD, segments[-1][1] if segments else 0.0)
        end = min(total, b * step + PAD)
        if index + 1 < len(pieces):
            next_start = pieces[index + 1][0] * step
            if end > next_start - PAD:   # pauses too short for both paddings: meet halfway
                end = (b * step + next_start) / 2
        if end > start:
            segments.append((round(start, 3), round(end, 3)))
    return segments


# --- cleaning and fitting subtitles -----------------------------------------------------
SCRIPTS = {  # languages not written in Latin letters, and their letters
    'ar': '؀-ۿݐ-ݿﭐ-﷿ﹰ-﻿', 'ur': '؀-ۿݐ-ݿﭐ-﷿ﹰ-﻿',
    'fa': '؀-ۿݐ-ݿﭐ-﷿ﹰ-﻿', 'hi': 'ऀ-ॿ', 'ru': 'Ѐ-ӿ',
    'uk': 'Ѐ-ӿ', 'bg': 'Ѐ-ӿ', 'el': 'Ͱ-Ͽἀ-῿', 'th': '฀-๿',
    'zh': '㐀-鿿', 'zh-tw': '㐀-鿿', 'ja': '぀-ヿ㐀-鿿', 'ko': '가-힯ᄀ-ᇿ',
}
SOUND_TAG = re.compile(r'^[\s\W]*[\[(♪*][^\])♪*]*[\])♪*][\s\W]*$')


def is_noise(text, language):
    """Speech recognisers sometimes describe sounds instead of words ("[Music]", or a word
    in another script during music). Those are not subtitles."""
    text = text.strip()
    if not text or SOUND_TAG.match(text) or not re.search(r'\w', text):
        return True
    letters = SCRIPTS.get(language)
    return bool(letters) and not re.search(f'[{letters}]', text)


WIDE = re.compile('[ᄀ-ᇿ぀-ヿ㐀-鿿가-힯＀-￯]')
NO_SPACES = {'zh', 'zh-tw', 'ja', 'th'}
BREAK_AFTER = re.compile(r'[,.;:!?،؛؟、。，！？：；…)\]]$')
MIN_SECONDS = 0.8           # shortest time a subtitle stays on screen


def line_chars(text, width, height, design, scale):
    """How many characters of this text fit on one subtitle line of the rendered video."""
    font = min(width, height) * DESIGNS[design][0] * scale
    usable = width * 0.88
    wide = len(WIDE.findall(text)) / max(1, len(text)) > 0.3
    glyph = 1.0 if wide else 0.56 if DESIGNS[design][1] else 0.5
    return max(8, int(usable / (font * glyph)))


def fit_cues(cues, language, width, height, design, scale, lines=2):
    """Split subtitles that would need more than `lines` lines on this video into
    consecutive subtitles, at natural breaks, sharing the time by length."""
    result = []
    for cue in cues:
        text = ' '.join(cue['text'].split())
        limit = line_chars(text, width, height, design, scale) * lines
        duration = cue['end'] - cue['start']
        count = max(1, math.ceil(len(text) / limit))
        count = max(1, min(count, int(duration // MIN_SECONDS)))
        if count == 1:
            result.append({**cue, 'text': text}); continue
        spaced = ' ' in text and language not in NO_SPACES
        units = text.split(' ') if spaced else list(text)
        joiner = ' ' if spaced else ''
        ends, position = [], 0
        for unit in units:
            position += len(unit) + (len(joiner) if ends else 0)
            ends.append(position)
        most = max(count, int(duration // MIN_SECONDS))
        while True:
            pieces = split_units(units, ends, joiner, len(text), count, limit)
            # A break at punctuation can leave one piece too long: then use one more piece.
            if count >= most or max(len(piece) for piece in pieces) <= limit:
                break
            count += 1
        total, cursor = sum(len(piece) for piece in pieces), cue['start']
        for index, piece in enumerate(pieces):
            finish = cue['end'] if index == len(pieces) - 1 else cursor + duration * len(piece) / total
            result.append({**cue, 'start': round(cursor, 3), 'end': round(finish, 3), 'text': piece})
            cursor = finish
    return result


def split_units(units, ends, joiner, length, count, limit):
    """Break points near equal shares of the text, preferring ones after punctuation."""
    breaks, last = [], 0
    for k in range(1, count):
        ideal = length * k / count
        candidates = range(last + 1, len(units))
        if not candidates:
            break
        options = [i for i in candidates if abs(ends[i - 1] - ideal) <= limit * 0.35]
        if not options:
            options = [min(candidates, key=lambda i: abs(ends[i - 1] - ideal))]
        best = min(options, key=lambda i: abs(ends[i - 1] - ideal) - (limit * 0.3 if BREAK_AFTER.search(units[i - 1]) else 0))
        breaks.append(best); last = best
    pieces = [joiner.join(units[a:b]) for a, b in zip([0] + breaks, breaks + [len(units)])]
    return [piece for piece in pieces if piece.strip()]


class WhisperSession:
    """One long-running Whisper bridge for many short phrases."""
    def __init__(self, language, relay):
        self.relay = relay
        self.process = subprocess.Popen([sys.executable, str(Path(__file__).with_name('whisper.py')), language, '--stream'],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def recognize(self, pcm):
        self.relay.reserve()
        self.process.stdin.write(len(pcm).to_bytes(4, 'big') + pcm)
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        value = json.loads(line or b'{}')
        if value.get('error') or 'text' not in value:
            raise JobError('speech_failed')
        return value

    def close(self):
        try:
            self.process.stdin.write((0).to_bytes(4, 'big'))
            self.process.stdin.close()
            self.process.wait(timeout=10)
        except Exception:
            self.process.kill()


# --- transcription -------------------------------------------------------------------
def transcribe_phrases(pcm, language, relay, report):
    """Non-English speech: Whisper, one natural phrase at a time, so each subtitle starts
    and ends with its phrase even though Whisper gives no word timing here."""
    segments = speech_segments(pcm)
    cues, approximate = [], False
    session = WhisperSession(language, relay)
    try:
        for index, (start, end) in enumerate(segments):
            value = session.recognize(pcm[round(start * 16000) * 2:round(end * 16000) * 2])
            if value.get('words'):
                for cue in words_to_cues(value['words']):
                    cues.append({**cue, 'start': cue['start'] + start, 'end': cue['end'] + start})
            elif value['text'].strip():
                approximate = True
                cues.append({'start': start, 'end': end, 'text': ' '.join(value['text'].split())})
            report(index + 1, len(segments))
    finally:
        session.close()
    return cues, approximate


def transcribe(audio_path, language, relay, report):
    """Timed cues for a 16 kHz mono WAV. English uses Parakeet word timing, other
    languages NVIDIA-hosted Whisper phrase by phrase (phrase-level timing)."""
    if language != 'en':
        with wave.open(str(audio_path), 'rb') as stream:
            pcm = stream.readframes(stream.getnframes())
        cues, approximate = transcribe_phrases(pcm, language, relay, report)
        cues = [c for c in cues if not is_noise(c['text'], language) and c['end'] > c['start']]
        cues.sort(key=lambda c: c['start'])
        return cues, approximate
    cues, approximate = [], False
    whisper = False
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
    cues = [c for c in cues if not is_noise(c['text'], language) and c['end'] > c['start']]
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
    if settings.get('translate_to') and settings['translate_to'] != settings['language'] \
            and (settings['language'] not in RIVA_LANGS or settings['translate_to'] not in RIVA_LANGS):
        raise JobError('translation_failed')  # Riva cannot translate this pair; the page does not offer it
    target = settings.get('translate_to') or settings['language']
    fonts = install_cjk_fonts() if (target in CJK or settings['language'] in CJK) else None

    relay.progress('transcribing', 0.1, 'Extracting the audio…', preview=preview)
    audio = work / 'audio.wav'
    extract_audio(source, audio)
    cues, approximate = transcribe(audio, settings['language'], relay,
                                   lambda done, total: relay.progress('transcribing', 0.1 + 0.45 * done / total, f'Transcribed {done} of {total} parts of the audio.'))
    if not cues:
        raise JobError('no_speech')

    translated = []
    if settings.get('translate_to') and settings['translate_to'] != settings['language']:
        relay.progress('translating', 0.56, 'Translating your subtitles…')
        try:
            translated = translate_riva(cues, settings['language'], settings['translate_to'], relay.chat,
                                        lambda done, total: relay.progress('translating', 0.56 + 0.14 * done / total, f'Translated {done} of {total} subtitles.'))
        except ValueError:
            raise JobError('translation_failed') from None

    if fonts:
        fonts.wait(timeout=600)
    size = render_size(width, height)
    scale = float(settings.get('size') or 1)
    # At most two lines on screen at a time, for this video's width and text size.
    cues = fit_cues(cues, settings['language'], *size, settings['style'], scale)
    if translated:
        translated = fit_cues(translated, settings['translate_to'], *size, settings['style'], scale)
    ass = work / 'captions.ass'
    ass.write_text(build_ass(translated or cues, *size, settings['style'], settings['position'], scale), encoding='utf-8')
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
