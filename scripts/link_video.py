"""Download supported website videos and publish caption exports using fixed paths."""
import json
import math
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit


class VideoSourceError(ValueError):
    def __init__(self, code):
        self.code=code
        super().__init__(code)


def download_link(url, directory, audio=True):
    parsed=urlsplit(url)
    if parsed.scheme not in {'http','https'} or not parsed.hostname or parsed.username or parsed.password:
        raise VideoSourceError('source_unavailable')
    host=parsed.hostname.lower()
    if any(host==domain or host.endswith('.'+domain) for domain in ['youtube.com','youtu.be','youtube-nocookie.com']):
        raise VideoSourceError('source_unavailable')
    import yt_dlp
    from fetch import QUALITY_PRESETS,apply_env_hardening
    directory=Path(directory).resolve();directory.mkdir(parents=True,exist_ok=True)
    def limit(info,*,incomplete=False):
        if info.get('duration') and info['duration']>1200:
            raise VideoSourceError('source_limit')
        if info.get('filesize') and info['filesize']>512*1024**2:
            raise VideoSourceError('source_limit')
    def progress(value):
        if value.get('downloaded_bytes',0)>512*1024**2:
            raise VideoSourceError('source_limit')
    class QuietLogger:
        def debug(self,*_):pass
        def warning(self,*_):pass
        def error(self,*_):pass
    options=apply_env_hardening({'format':QUALITY_PRESETS['720p'],'outtmpl':str(directory/'source.%(ext)s'),
        'merge_output_format':'mp4','noplaylist':True,'playlistend':1,'quiet':True,'no_warnings':True,'logger':QuietLogger(),
        'max_filesize':512*1024**2,'socket_timeout':30,'retries':2,'fragment_retries':2,
        'match_filter':limit,'progress_hooks':[progress]})
    stage='download'
    try:
        with yt_dlp.YoutubeDL(options) as downloader:
            downloader.extract_info(url,download=True)
        stage='locate'
        # Redirected downloads may have no recognized extension (unknown_video).
        # Inspect the actual media with ffprobe instead of requiring a filename suffix.
        candidates=[p for p in directory.glob('source.*') if p.is_file() and p.suffix.lower() not in {'.part','.ytdl','.temp'}]
        if not candidates:
            raise VideoSourceError('source_unavailable')
        source=max(candidates,key=lambda p:p.stat().st_size)
        if source.stat().st_size>512*1024**2:
            raise VideoSourceError('source_limit')
        stage='probe'
        probe=subprocess.run(['ffprobe','-v','error','-show_streams','-show_format','-of','json',str(source)],capture_output=True,check=True,timeout=30)
        metadata=json.loads(probe.stdout);duration=float(metadata['format']['duration'])
        if not math.isfinite(duration) or duration<=0 or duration>1200:
            raise VideoSourceError('source_limit')
        if not any(stream.get('codec_type')=='audio' for stream in metadata['streams']):
            raise VideoSourceError('source_unavailable')
        if not audio:
            return source,None
        audio=directory/'audio.wav'
        stage='extract audio'
        subprocess.run(['ffmpeg','-v','error','-nostdin','-y','-i',str(source),'-vn','-ar','16000','-ac','1','-c:a','pcm_s16le',str(audio)],capture_output=True,check=True,timeout=300)
        return source,audio
    except VideoSourceError as error:
        print(f'Video source {stage}: {error.code}.',file=sys.stderr)
        raise
    except Exception as error:
        # Log only stage/type/status, never downloader messages containing source URLs.
        status=re.search(r'HTTP Error (\d{3})',str(error))
        print(f'Video source {stage} failed ({type(error).__name__})'+(' HTTP '+status[1] if status else '')+'.',file=sys.stderr)
        raise VideoSourceError('source_unavailable') from None


STREAMABLE={'http','https','m3u8','m3u8_native'}


def stream_frame(url, target, at=1.0):
    """A preview frame read from the video stream without downloading the video.

    Returns {'frame': jpeg bytes, 'preview': {width, height, duration}} or None when the
    site gives no directly readable stream (the caller then waits for the download).
    Raises VideoSourceError only for clear answers: unsupported link or too long."""
    parsed=urlsplit(url)
    if parsed.scheme not in {'http','https'} or not parsed.hostname or parsed.username or parsed.password:
        raise VideoSourceError('source_unavailable')
    if any(parsed.hostname.lower()==d or parsed.hostname.lower().endswith('.'+d) for d in ['youtube.com','youtu.be','youtube-nocookie.com']):
        raise VideoSourceError('source_unavailable')
    try:
        import yt_dlp
        from fetch import QUALITY_PRESETS,apply_env_hardening
        class QuietLogger:
            def debug(self,*_):pass
            def warning(self,*_):pass
            def error(self,*_):pass
        options=apply_env_hardening({'format':QUALITY_PRESETS['720p'],'noplaylist':True,'playlistend':1,'quiet':True,
            'no_warnings':True,'logger':QuietLogger(),'socket_timeout':20,'retries':1})
        with yt_dlp.YoutubeDL(options) as extractor:
            info=extractor.extract_info(url,download=False)
        if info.get('_type')=='playlist':
            info=(info.get('entries') or [None])[0] or {}
    except Exception:
        return None  # the full download reports the real error
    duration=info.get('duration')
    if duration and duration>1200:
        raise VideoSourceError('source_limit')
    formats=info.get('requested_formats') or [info]
    video=next((f for f in formats if f.get('url') and f.get('vcodec')!='none'),None)
    if not video or (video.get('protocol') or 'https').split('+')[0] not in STREAMABLE:
        return None
    headers=''.join(f'{k}: {v}\r\n' for k,v in (video.get('http_headers') or info.get('http_headers') or {}).items() if '\n' not in str(v))
    seek=min(at,(duration or 10)/10)
    command=['ffmpeg','-v','error','-nostdin','-y']+(['-headers',headers] if headers else [])+[
        '-ss',f'{seek:.2f}','-i',video['url'],'-frames:v','1','-vf',"scale='min(960,iw)':-2",'-q:v','4',str(target)]
    try:
        subprocess.run(command,capture_output=True,check=True,timeout=45)
        frame=Path(target).read_bytes()
    except Exception:
        return None
    if frame[:2]!=b'\xff\xd8' or len(frame)>2000000:
        return None
    width,height=video.get('width'),video.get('height')
    if not (width and height):
        try:
            probe=subprocess.run(['ffprobe','-v','error','-select_streams','v:0','-show_entries','stream=width,height','-of','json',str(target)],capture_output=True,check=True,timeout=15)
            stream=json.loads(probe.stdout)['streams'][0];width,height=stream['width'],stream['height']
        except Exception:
            return None
    return {'frame':frame,'preview':{'width':int(width),'height':int(height),'duration':round(float(duration or 0),2)}}


def publish_captioned(source,subtitles,style,directory,job_id):
    from caption import STYLES,validate_srt
    if style not in STYLES:
        raise ValueError('Unknown caption style.')
    directory=Path(directory).resolve();directory.mkdir(parents=True,exist_ok=True)
    (directory/'captions.srt').write_text(validate_srt(subtitles),encoding='utf-8')
    output=directory/'captioned.mp4'
    subprocess.run(['ffmpeg','-v','error','-nostdin','-y','-i',str(source),'-vf',f"subtitles=captions.srt:force_style='{STYLES[style]}'",'-c:v','libx264','-preset','fast','-crf','22','-c:a','aac','-movflags','+faststart',str(output)],cwd=directory,capture_output=True,check=True,timeout=1800)
    # Repository is fixed; no caller-controlled upload destination or CLI flags.
    repository='Saad-Hassan25/SST';tag='job-'+job_id
    subprocess.run(['gh','release','create',tag,'--repo',repository,'--title','Captioned video '+job_id,'--notes','status: done\nmode: captions'],capture_output=True,check=True,timeout=30)
    subprocess.run(['gh','release','upload',tag,str(output),str(directory/'captions.srt'),'--repo',repository,'--clobber'],capture_output=True,check=True,timeout=300)
    return f'https://github.com/{repository}/releases/download/{tag}/captioned.mp4'


def subtitle_cues(text):
    from caption import validate_srt
    result=[]
    def seconds(value):
        hours,minutes,rest=value.split(':');secs,ms=rest.split(',')
        return int(hours)*3600+int(minutes)*60+int(secs)+int(ms)/1000
    for block in validate_srt(text).strip().split('\n\n'):
        lines=block.splitlines();start,end=lines[1].split(' --> ')
        result.append({'start':seconds(start),'end':seconds(end),'text':'\n'.join(lines[2:])})
    return result
