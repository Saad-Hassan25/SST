"""Isolated Riva client; keeps its protobuf version separate from SAM Audio."""
import json
import os
import sys

import riva.client

auth = riva.client.Auth(uri='grpc.nvcf.nvidia.com:443', use_ssl=True, metadata_args=[
    ['function-id', 'b702f636-f60c-4a3d-a6f4-f3568c13bd7d'],
    ['authorization', 'Bearer ' + os.environ['NVIDIA_API_KEY']]])
config = riva.client.RecognitionConfig(
    encoding=riva.client.AudioEncoding.LINEAR_PCM, sample_rate_hertz=16000,
    language_code='multi' if sys.argv[1] == 'auto' else sys.argv[1].split('-')[0],
    max_alternatives=1, enable_word_time_offsets=True, enable_automatic_punctuation=True)
ERROR = 'NVIDIA Whisper could not process this audio. Check model access, language and API quota.'


def recognize(service, pcm):
    result = service.offline_recognize(pcm, config)
    words, texts = [], []
    for item in result.results:
        if item.alternatives:
            alt = item.alternatives[0]
            texts.append(alt.transcript)
            words.extend({'text': w.word, 'start': w.start_time / 1000, 'end': w.end_time / 1000} for w in alt.words)
    return {'text': ' '.join(texts), 'words': words}


if len(sys.argv) > 2 and sys.argv[2] == '--stream':
    # Many pieces over one connection: each is a 4-byte big-endian length and that many
    # bytes of 16 kHz mono PCM; each answer is one JSON line. Length 0 ends the stream.
    service = riva.client.ASRService(auth)
    while True:
        header = sys.stdin.buffer.read(4)
        size = int.from_bytes(header, 'big') if len(header) == 4 else 0
        if not size:
            break
        pcm = sys.stdin.buffer.read(size)
        try:
            answer = recognize(service, pcm)
        except Exception:
            answer = {'error': ERROR}
        sys.stdout.write(json.dumps(answer) + '\n')
        sys.stdout.flush()
    sys.exit(0)

try:
    print(json.dumps(recognize(riva.client.ASRService(auth), sys.stdin.buffer.read())))
except Exception:
    print(json.dumps({'error': ERROR}))
    sys.exit(1)
