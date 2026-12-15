import importlib.util
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

scripts=Path(__file__).parents[1]/'scripts'
sys.path.insert(0,str(scripts))
import media_job
import send_email
import link_video


class BackgroundMediaTests(unittest.TestCase):
    def test_riva_outage_uses_backups_and_skips_failed_models_on_later_batches(self):
        cues=[{'start':i*2,'end':i*2+1,'text':'Hello'} for i in range(9)]
        calls=[]
        def chat(model,messages):
            calls.append(model)
            if 'riva-translate' in model:
                raise OSError('HTTP 503')
            if 'nemotron' in model:
                return '[0] Incomplete translation'
            import re
            return ' '.join(marker+' Translated' for marker in re.findall(r'\[\d+\]',messages[1]['content']))
        result=media_job.translate_cues(cues,'en','es',chat)
        self.assertEqual(calls,['nvidia/riva-translate-4b-instruct-v2','nvidia/nemotron-3.5-lightning-30b-a3b','deepseek-ai/deepseek-v4.1-flash','deepseek-ai/deepseek-v4.1-flash'])
        self.assertEqual([(c['start'],c['end']) for c in result],[(c['start'],c['end']) for c in cues])
        with self.assertRaises(ValueError):
            media_job.translate_cues(cues,'en','es',lambda *_:'[0] Missing cues')

    def test_backup_after_failed_pivot_receives_original_source_and_languages(self):
        calls=[]
        def chat(model,messages):
            calls.append((model,messages))
            if len(calls)==1:
                return '[0] English pivot'
            if len(calls)==2:
                raise TimeoutError('Riva unavailable')
            return '[0] Bonjour'
        result=media_job.translate_cues([{'start':.2,'end':2.5,'text':'Original Arabic source'}],'ar','fr',chat)
        self.assertEqual(result[0]['text'],'Bonjour')
        self.assertEqual(calls[2][1][1]['content'],'[0] Original Arabic source')
        self.assertIn('from ar to fr',calls[2][1][0]['content'])

    def test_redirected_video_without_a_known_extension_is_probed_as_media(self):
        class Downloader:
            def __init__(self,options): self.options=options
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def extract_info(self,url,download):
                self.asserted_url=url
                Path(self.options['outtmpl'].replace('%(ext)s','unknown_video')).write_bytes(b'video content')
        modules={'yt_dlp':SimpleNamespace(YoutubeDL=Downloader),'fetch':SimpleNamespace(QUALITY_PRESETS={'720p':'best'},apply_env_hardening=lambda options:options)}
        metadata=b'{"format":{"duration":"7.4"},"streams":[{"codec_type":"video"},{"codec_type":"audio"}]}'
        with tempfile.TemporaryDirectory() as directory,patch.dict(sys.modules,modules),patch.object(link_video.subprocess,'run',return_value=SimpleNamespace(stdout=metadata)) as run:
            source,audio=link_video.download_link('https://example.org/watch/123',directory)
            self.assertEqual(source.name,'source.unknown_video')
            self.assertEqual(audio.name,'audio.wav')
            self.assertEqual(run.call_args_list[0].args[0][0],'ffprobe')
            self.assertEqual(run.call_args_list[1].args[0][0],'ffmpeg')

    def test_edited_subtitle_render_uses_fixed_paths_and_preserves_timing(self):
        subtitles='1\n00:00:00,160 --> 00:00:01,000\nEdited <i>words</i>\nSecond line\n\n2\n00:00:02,000 --> 00:00:03,000\nFinal words\n'
        cues=link_video.subtitle_cues(subtitles)
        self.assertEqual(cues[0],{'start':.16,'end':1,'text':'Edited words\nSecond line'})
        self.assertEqual(cues[1]['start'],2)
        with tempfile.TemporaryDirectory() as directory,patch.object(link_video.subprocess,'run') as run:
            job_id='12345678-1234-4123-8123-123456789abc'
            url=link_video.publish_captioned(Path(directory)/'source.mp4',subtitles,'bold',directory,job_id)
            calls=run.call_args_list
            self.assertEqual(calls[0].args[0][0],'ffmpeg')
            self.assertIn("subtitles=captions.srt:force_style='",' '.join(calls[0].args[0]))
            self.assertEqual(calls[0].kwargs['cwd'],Path(directory).resolve())
            self.assertIn('Edited words',Path(directory,'captions.srt').read_text(encoding='utf-8'))
            self.assertEqual(calls[1].args[0][:4],['gh','release','create','job-'+job_id])
            self.assertEqual(url,f'https://github.com/Saad-Hassan25/SST/releases/download/job-{job_id}/captioned.mp4')
            with self.assertRaises(ValueError):
                link_video.publish_captioned(Path(directory)/'source.mp4',subtitles,'untrusted filter',directory,job_id)

    def test_link_download_rejects_unsupported_protocol_and_hosted_youtube(self):
        for url in ['file:///etc/passwd','https://user:password@example.org/video','https://youtu.be/123']:
            with self.assertRaises(link_video.VideoSourceError) as caught:
                link_video.download_link(url,'.')
            self.assertEqual(caught.exception.code,'source_unavailable')

    def test_translated_subtitles_keep_boundaries_and_export_unicode(self):
        cues=[{'start':.16,'end':.96,'text':'Hello.'},{'start':2,'end':3,'text':'Welcome.'}]
        calls=[]
        def chat(model,messages):
            calls.append(model)
            return '[0] مرحباً. [1] أهلاً.'
        result=media_job.translate_cues(cues,'en','ar',chat)
        self.assertEqual([(c['start'],c['end']) for c in result],[(.16,.96),(2,3)])
        files=media_job.exports(cues,result)
        self.assertIn('00:00:00,160 --> 00:00:00,960',files['translated.srt'])
        self.assertIn('مرحباً',files['translation.txt'])
        self.assertEqual(calls,['nvidia/riva-translate-4b-instruct-v2'])
        with self.assertRaises(ValueError):
            media_job.translate_cues(cues,'en','ar',lambda *_:'[0] One missing cue')

    def test_email_attachments_and_explicit_sending_status(self):
        with patch.dict(os.environ,{'GMAIL_USERNAME':'sender@example.com','GMAIL_APP_PASSWORD':'test-only'}),patch.object(send_email.smtplib,'SMTP_SSL') as smtp:
            sent=send_email.send_notification('recipient@example.com','Your recording is ready','Ready.',attachments={'transcript.txt':'Hello','translated.srt':'مرحبا'})
            self.assertTrue(sent)
            message=smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
            self.assertEqual(message['To'],'recipient@example.com')
            self.assertEqual([p.get_filename() for p in message.iter_attachments()],['transcript.txt','translated.srt'])
        with patch.dict(os.environ,{'GMAIL_USERNAME':'sender@example.com','GMAIL_APP_PASSWORD':'test-only'}),patch.object(send_email.smtplib,'SMTP_SSL',side_effect=OSError('test failure')):
            self.assertFalse(send_email.send_notification('recipient@example.com','Ready','Ready.'))

    def test_word_timing_does_not_use_estimated_timings_for_parakeet(self):
        result=media_job.words_to_cues([{'text':'Hello','start':.16,'end':.48},{'text':'everyone.','start':.64,'end':.96}])
        self.assertEqual(result,[{'start':.16,'end':.96,'text':'Hello everyone.'}])



class ContextTranslation(unittest.TestCase):
    cues=[{'start':i,'end':i+1,'text':t} for i,t in enumerate(['واحد','اثنان','ثلاثة'])]

    def reply(self,texts):
        import json
        return json.dumps([{'id':i,'text':t} for i,t in enumerate(texts)])

    def test_whole_transcript_is_context_and_strong_model_goes_first(self):
        calls=[]
        def chat(model,messages):
            calls.append((model,messages[0]['content'],messages[1]['content']))
            return self.reply(['one','two','three'])
        out=media_job.translate_cues(self.cues,'ar','en',chat,context='واحد\nاثنان\nثلاثة',prefer_llm=True)
        self.assertEqual([c['text'] for c in out],['one','two','three'])
        self.assertEqual([c['start'] for c in out],[0,1,2])
        self.assertEqual(calls[0][0],media_job.CONTEXT_MODELS[0])
        self.assertIn('Whole transcript',calls[0][1]);self.assertIn('ثلاثة',calls[0][1])

    def test_merged_or_shifted_lines_fall_back_line_by_line(self):
        import json
        calls=[]
        def chat(model,messages):
            lines=json.loads(messages[1]['content']);calls.append((model,len(lines)))
            if len(lines)>1:  # merges the first two lines in the batch answer
                return self.reply(['one two','three'])
            if model==media_job.CONTEXT_MODELS[0] and lines[0]['text']=='اثنان':
                return self.reply(['two '*30])  # completes the text from memory: too long
            return self.reply([{'واحد':'one','اثنان':'two','ثلاثة':'three'}[lines[0]['text']]])
        riva_calls=[]
        def riva_chat(model,messages):
            if model=='nvidia/riva-translate-4b-instruct-v2':
                riva_calls.append(messages[1]['content']);return '[0] two (riva)'
            return chat(model,messages)
        out=media_job.translate_cues(self.cues,'ar','en',riva_chat,context='x',prefer_llm=True)
        self.assertEqual([c['text'] for c in out],['one','two (riva)','three'])
        self.assertEqual(len(riva_calls),1)  # only the failing line went to Riva
        self.assertNotIn((media_job.CONTEXT_MODELS[1],1),calls)  # the fast model was not needed

    def test_classic_path_is_unchanged_without_context(self):
        calls=[]
        def chat(model,messages):
            calls.append(model);return '[0] one [1] two [2] three'
        media_job.translate_cues(self.cues,'ar','en',chat)
        self.assertEqual(calls[0],'nvidia/riva-translate-4b-instruct-v2')


if __name__=='__main__':
    unittest.main()
