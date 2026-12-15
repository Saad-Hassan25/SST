import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

scripts = Path(__file__).parents[1] / 'scripts'
sys.path.insert(0, str(scripts))
import caption_job
from media_job import split_segment


class SplitSegment(unittest.TestCase):
    def test_short_text_is_one_cue(self):
        self.assertEqual(split_segment('Hello there.', 2, 5), [{'start': 2, 'end': 5, 'text': 'Hello there.'}])

    def test_long_text_is_split_in_order_and_covers_the_block(self):
        text = ('This is a long sentence that Whisper returned for a whole block. ' * 4).strip()
        cues = split_segment(text, 10, 18)
        self.assertGreater(len(cues), 1)
        self.assertTrue(all(len(c['text']) <= 80 for c in cues))
        self.assertEqual(cues[0]['start'], 10)
        self.assertEqual(cues[-1]['end'], 18)
        for before, after in zip(cues, cues[1:]):
            self.assertAlmostEqual(before['end'], after['start'])
        self.assertEqual(' '.join(c['text'] for c in cues), text)

    def test_unspaced_scripts_split_by_character(self):
        text = '这是一个很长的句子没有空格所以需要按字符拆分成几条字幕才能读得清楚明白'
        cues = split_segment(text, 0, 8)
        self.assertGreater(len(cues), 1)
        self.assertEqual(''.join(c['text'] for c in cues), text)

    def test_empty_or_invalid_ranges_give_nothing(self):
        self.assertEqual(split_segment('   ', 0, 8), [])
        self.assertEqual(split_segment('Hello', 5, 5), [])


def tone(seconds, loud=True):
    """16 kHz mono PCM: a voiced tone, or quiet noise."""
    import math, random
    random.seed(len(str(seconds)))
    count = int(seconds * 16000)
    if loud:
        values = [int(9000 * math.sin(2 * math.pi * 220 * i / 16000)) for i in range(count)]
    else:
        values = [random.randint(-60, 60) for _ in range(count)]
    from array import array
    return array('h', values).tobytes()


class Phrases(unittest.TestCase):
    def test_phrases_follow_pauses(self):
        pcm = tone(2) + tone(0.6, False) + tone(3) + tone(0.8, False) + tone(1.5)
        segments = caption_job.speech_segments(pcm)
        self.assertEqual(len(segments), 3)
        for (start, end), (want_start, want_end) in zip(segments, [(0, 2), (2.6, 5.6), (6.4, 7.9)]):
            self.assertAlmostEqual(start, want_start, delta=0.2)
            self.assertAlmostEqual(end, want_end, delta=0.2)
        for before, after in zip(segments, segments[1:]):
            self.assertLessEqual(before[1], after[0])

    def test_short_silences_inside_words_do_not_split(self):
        # 0.1 s stops (like the closure of q or t) are not pauses.
        pcm = b''.join(tone(0.7) + tone(0.1, False) for _ in range(5))
        self.assertEqual(len(caption_job.speech_segments(pcm)), 1)

    def test_long_speech_is_cut_at_its_longest_pause(self):
        pcm = tone(4) + tone(0.12, False) + tone(1) + tone(0.25, False) + tone(3)
        segments = caption_job.speech_segments(pcm)
        self.assertEqual(len(segments), 2)
        self.assertAlmostEqual(segments[0][1], 5.25, delta=0.25)

    def test_no_pauses_at_all_falls_back_to_even_windows(self):
        segments = caption_job.speech_segments(tone(20))
        self.assertGreaterEqual(len(segments), 2)
        self.assertTrue(all(end - start <= caption_job.HARD_PHRASE for start, end in segments))


class Cleaning(unittest.TestCase):
    def test_sound_labels_and_wrong_script_are_noise(self):
        for text in ['[Music]', '(applause)', '♪ ♪', '...', '']:
            self.assertTrue(caption_job.is_noise(text, 'en'), text)
        self.assertTrue(caption_job.is_noise('Music', 'ar'))
        self.assertTrue(caption_job.is_noise('Thank you.', 'ja'))
        self.assertFalse(caption_job.is_noise('لك الحمد', 'ar'))
        self.assertFalse(caption_job.is_noise('Music is life', 'en'))
        self.assertFalse(caption_job.is_noise('Привет', 'ru'))

    def test_long_subtitles_are_fitted_to_two_lines(self):
        cue = {'start': 10, 'end': 18, 'text': 'So that its fasting, its night prayer, and the Night of Decree prayer are with faith and seeking reward'}
        limit = caption_job.line_chars(cue['text'], 716, 1152, 'classic', 1.0) * 2
        fitted = caption_job.fit_cues([cue], 'en', 716, 1152, 'classic', 1.0)
        self.assertGreater(len(fitted), 1)
        self.assertTrue(all(len(c['text']) <= limit for c in fitted))
        self.assertEqual(' '.join(c['text'] for c in fitted), cue['text'])
        self.assertEqual((fitted[0]['start'], fitted[-1]['end']), (10, 18))
        self.assertTrue(fitted[0]['text'].endswith(','))  # breaks after punctuation when it can

    def test_fitting_follows_width_and_size(self):
        cue = {'start': 0, 'end': 10, 'text': 'A sentence that is long enough to need splitting on a narrow vertical video for sure.'}
        self.assertEqual(len(caption_job.fit_cues([cue], 'en', 1920, 1080, 'classic', 1.0)), 1)
        self.assertGreater(len(caption_job.fit_cues([cue], 'en', 1080, 1920, 'classic', 1.6)), 1)

    def test_fitting_never_flashes_text(self):
        cue = {'start': 0, 'end': 1.0, 'text': 'word ' * 40}
        fitted = caption_job.fit_cues([cue], 'en', 640, 360, 'classic', 1.0)
        self.assertEqual(len(fitted), 1)  # too short to split: better long than unreadably fast

    def test_unspaced_scripts_split_by_character(self):
        cue = {'start': 0, 'end': 9, 'text': '这是一个很长的句子，没有空格，所以需要按字符拆分成几条字幕才能读得清楚明白，而且不能太长。'}
        fitted = caption_job.fit_cues([cue], 'zh', 360, 640, 'classic', 1.0)
        self.assertGreater(len(fitted), 1)
        self.assertEqual(''.join(c['text'] for c in fitted), cue['text'])


class Rendering(unittest.TestCase):
    def test_render_size_is_even_and_capped(self):
        self.assertEqual(caption_job.render_size(1280, 720), (1280, 720))
        self.assertEqual(caption_job.render_size(3840, 2160), (1920, 1080))
        self.assertEqual(caption_job.render_size(2160, 3840), (1080, 1920))
        width, height = caption_job.render_size(1001, 777)
        self.assertEqual((width % 2, height % 2), (0, 0))

    def test_ass_sizes_follow_the_shorter_side_and_position(self):
        cues = [{'start': 0, 'end': 1.5, 'text': 'Line one\nLine two'}]
        landscape = caption_job.build_ass(cues, 1920, 1080, 'classic', 'bottom')
        vertical = caption_job.build_ass(cues, 1080, 1920, 'classic', 'top')
        style = lambda ass: [line for line in ass.splitlines() if line.startswith('Style: ')][0].split(',')
        self.assertEqual(style(landscape)[2], str(round(1080 * 0.06)))
        self.assertEqual(style(vertical)[2], style(landscape)[2])
        self.assertEqual(style(landscape)[18], '2')
        self.assertEqual(style(vertical)[18], '8')
        self.assertIn('PlayResX: 1080', vertical)
        self.assertIn('Dialogue: 0,0:00:00.00,0:00:01.50,Default,,0,0,0,,Line one\\NLine two', landscape)
        boxed = caption_job.build_ass(cues, 1280, 720, 'boxed', 'middle')
        self.assertEqual(style(boxed)[15], '3')
        self.assertEqual(style(boxed)[21], '0')

    def test_size_slider_scales_text_and_outline(self):
        cues = [{'start': 0, 'end': 1, 'text': 'Hi'}]
        style = lambda ass: [line for line in ass.splitlines() if line.startswith('Style: ')][0].split(',')
        normal = style(caption_job.build_ass(cues, 1920, 1080, 'bold', 'bottom'))
        large = style(caption_job.build_ass(cues, 1920, 1080, 'bold', 'bottom', 1.5))
        small = style(caption_job.build_ass(cues, 1920, 1080, 'bold', 'bottom', 0.6))
        self.assertEqual(large[2], str(round(1080 * 0.072 * 1.5)))
        self.assertEqual(small[2], str(round(1080 * 0.072 * 0.6)))
        self.assertAlmostEqual(float(large[16]), float(normal[16]) * 1.5, delta=0.1)
        self.assertEqual(large[21], normal[21])  # margins stay put

    def test_ass_text_cannot_inject_overrides(self):
        ass = caption_job.build_ass([{'start': 0, 'end': 1, 'text': '{\\fs200}Hi \\N there\x07'}], 640, 360, 'bold', 'bottom')
        dialogue = ass.splitlines()[-1]
        self.assertTrue(dialogue.endswith(',fs200Hi N there'))

    def test_output_name(self):
        self.assertEqual(caption_job.output_name({'name': 'My Holiday (final).MOV'}, {'language': 'en', 'translate_to': 'ur'}),
                         'My_Holiday_final-subtitled-ur.mp4')
        self.assertEqual(caption_job.output_name({'name': ''}, {'language': 'es', 'translate_to': None}), 'video-subtitled-es.mp4')


class LinkRelay:
    def __init__(self, settings):
        self.settings, self.calls, self.outputs, self.result = settings, [], {}, None

    def get(self, path):
        return {'status': 'queued', 'source_type': 'link', 'source_url': 'https://example.org/v/1', 'chunk_count': 0, 'size': 0, 'name': '', 'settings': self.settings}

    def put_bytes(self, path, data, content_type='application/octet-stream'):
        self.calls.append(('put', path.split('/')[1]))
        if path.startswith('/output/'):
            self.outputs[int(path.rsplit('/', 1)[1])] = data
        return {'ok': True}

    def progress(self, stage, progress, message, **extra):
        self.calls.append(('progress', stage, 'preview' in extra))

    def chat(self, *args, **kwargs):
        raise AssertionError

    def post(self, path, value):
        self.result = value
        return {'ok': True}


class FakeRelay:
    """Plays the relay's runner API in memory."""
    def __init__(self, source, settings):
        self.source, self.settings = source, settings
        self.events, self.outputs, self.result, self.frame = [], {}, None, None
        self.cancelled = False

    def get(self, path):
        assert path == '/manifest'
        return {'status': 'uploading' if not self.settings else 'queued', 'source_type': 'upload',
                'chunk_count': 2, 'size': len(self.source), 'name': 'Clip.mp4', 'settings': self.settings}

    def get_bytes(self, path):
        index = int(path.rsplit('/', 1)[1])
        half = len(self.source) // 2
        return self.source[:half] if index == 0 else self.source[half:]

    def put_bytes(self, path, data, content_type='application/octet-stream'):
        if path == '/frame':
            self.frame = data
        else:
            self.outputs[int(path.rsplit('/', 1)[1])] = data
        return {'ok': True}

    def progress(self, stage, progress, message, **extra):
        if self.cancelled:
            raise caption_job.JobError('cancelled')
        self.events.append((stage, progress))

    def chat(self, *args, **kwargs):
        raise AssertionError('translation is patched in these tests')

    def post(self, path, value):
        assert path == '/result'
        self.result = value
        return {'ok': True}


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg is not installed')
class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix='caption-test-'))
        self.addCleanup(shutil.rmtree, self.work, True)
        clip = self.work / 'clip.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=360x640:rate=25:duration=3',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:duration=3', '-shortest', '-c:v', 'libx264',
                        '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(clip)], check=True, capture_output=True)
        self.source = clip.read_bytes()

    def test_upload_job_transcribes_translates_and_renders(self):
        relay = FakeRelay(self.source, {'language': 'en', 'translate_to': 'es', 'style': 'boxed', 'position': 'bottom'})
        cues = [{'start': 0.2, 'end': 1.4, 'text': 'Hello world'}, {'start': 1.5, 'end': 2.8, 'text': 'Second line'}]
        translated = [{'start': 0.2, 'end': 1.4, 'text': 'Hola mundo'}, {'start': 1.5, 'end': 2.8, 'text': 'Segunda línea'}]
        with patch.object(caption_job, 'Relay', return_value=relay), \
                patch.object(caption_job, 'transcribe', return_value=(cues, False)) as transcribe, \
                patch.object(caption_job, 'translate_riva', return_value=translated):
            caption_job.run('12345678-1234-4123-8123-123456789abc', self.work)
        self.assertEqual(transcribe.call_args.args[1], 'en')
        self.assertEqual(relay.frame[:2], b'\xff\xd8')
        stages = [stage for stage, _ in relay.events]
        self.assertEqual([s for i, s in enumerate(stages) if s not in stages[:i]], ['fetching', 'transcribing', 'translating', 'rendering', 'saving'])
        result = relay.result
        self.assertEqual(result['video']['name'], 'Clip-subtitled-es.mp4')
        self.assertEqual(result['video']['chunks'], len(relay.outputs))
        video = b''.join(relay.outputs[i] for i in sorted(relay.outputs))
        self.assertEqual(len(video), result['video']['size'])
        output = self.work / 'check.mp4'
        output.write_bytes(video)
        duration, width, height = caption_job.probe(output)
        self.assertEqual((width, height), (360, 640))
        self.assertAlmostEqual(duration, 3, delta=0.3)
        self.assertIn('translated.srt', result['files'])
        self.assertIn('Hola mundo', result['files']['translated.srt'])

    def test_job_without_settings_waits_for_them_then_continues(self):
        relay = FakeRelay(self.source, None)
        chosen = {'language': 'en', 'translate_to': None, 'style': 'yellow', 'position': 'top'}
        with patch.object(caption_job, 'Relay', return_value=relay), \
                patch.object(caption_job, 'wait_for_settings', return_value={'settings': chosen}), \
                patch.object(caption_job, 'transcribe', return_value=([{'start': 0, 'end': 2, 'text': 'Hi'}], False)), \
                patch.object(caption_job, 'translate_riva') as translate:
            caption_job.run('12345678-1234-4123-8123-123456789abc', self.work)
        translate.assert_not_called()
        self.assertIn('awaiting_settings', [stage for stage, _ in relay.events])
        self.assertEqual(relay.result['translated_cues'], [])
        self.assertEqual(relay.result['video']['name'], 'Clip-subtitled-en.mp4')

    def test_link_preview_comes_from_the_stream_before_the_download(self):
        import link_video
        relay = LinkRelay({'language': 'en', 'translate_to': None, 'style': 'classic', 'position': 'bottom', 'size': 1.3})
        source = self.work / 'downloaded.mp4'
        source.write_bytes(self.source)
        order = []
        quick = {'frame': b'\xff\xd8quick', 'preview': {'width': 360, 'height': 640, 'duration': 3}}
        def stream_frame(url, target):
            order.append('stream')
            return quick
        def download_link(url, directory, audio=True):
            order.append(('download', audio, len([c for c in relay.calls if c[:2] == ('put', 'frame')])))
            return source, None
        built = []
        original_build = caption_job.build_ass
        with patch.object(caption_job, 'Relay', return_value=relay), \
                patch.object(link_video, 'stream_frame', stream_frame), patch.object(link_video, 'download_link', download_link), \
                patch.object(caption_job, 'build_ass', side_effect=lambda *a: built.append(a) or original_build(*a)), \
                patch.object(caption_job, 'transcribe', return_value=([{'start': 0, 'end': 2, 'text': 'Hi'}], False)):
            caption_job.run('12345678-1234-4123-8123-123456789abc', self.work)
        # Frame sent before the download started; the download skips audio; no second frame.
        self.assertEqual(order, ['stream', ('download', False, 1)])
        self.assertEqual([c for c in relay.calls if c[0] == 'put' and c[1] == 'frame'], [('put', 'frame')])
        self.assertIn(('progress', 'fetching', True), relay.calls)
        self.assertEqual(built[0][-1], 1.3)
        self.assertEqual(relay.result['video']['name'], 'video-subtitled-en.mp4')

    def test_untranslatable_pair_fails_clearly(self):
        relay = FakeRelay(self.source, {'language': 'ur', 'translate_to': 'en', 'style': 'classic', 'position': 'bottom'})
        with patch.object(caption_job, 'Relay', return_value=relay), patch.object(caption_job, 'transcribe') as transcribe:
            with self.assertRaises(caption_job.JobError) as caught:
                caption_job.run('12345678-1234-4123-8123-123456789abc', self.work)
        self.assertEqual(caught.exception.code, 'translation_failed')
        transcribe.assert_not_called()  # fails before spending time on speech

    def test_audio_free_video_is_rejected(self):
        silent = self.work / 'silent.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=320x240:rate=25:duration=1',
                        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(silent)], check=True, capture_output=True)
        with self.assertRaises(caption_job.JobError) as caught:
            caption_job.probe(silent)
        self.assertEqual(caught.exception.code, 'no_audio')


class RelayProgress(unittest.TestCase):
    def test_a_cancelled_job_stops_the_runner(self):
        with patch.dict('os.environ', {'WHISPER_BRIDGE_KEY': 'key'}):
            relay = caption_job.Relay('12345678-1234-4123-8123-123456789abc')
        conflict = urllib.error.HTTPError('url', 409, 'Conflict', {}, None)
        with patch.object(relay, 'post', side_effect=conflict):
            with self.assertRaises(caption_job.JobError) as caught:
                relay.progress('rendering', 0.5, 'Working')
        self.assertEqual(caught.exception.code, 'cancelled')
        with patch.object(relay, 'post', side_effect=urllib.error.URLError('offline')):
            relay.progress('rendering', 0.5, 'Working')  # a network blip is not fatal


if __name__ == '__main__':
    unittest.main()
