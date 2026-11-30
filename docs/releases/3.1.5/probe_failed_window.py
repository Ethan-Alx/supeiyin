"""Read-only input, isolated 30-second acoustic diagnosis. No user DB writes."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

root = Path(sys.argv[1])
shared = Path(os.environ['LOCALAPPDATA']) / 'InkForgeSubtitleAligner'
os.environ['PATH'] = str(shared / 'bin') + os.pathsep + os.environ['PATH']
spec = importlib.util.spec_from_file_location('diagnostic_worker', root / 'worker.py')
worker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = worker
spec.loader.exec_module(worker)
import stable_whisper
model_name = sys.argv[2] if len(sys.argv) > 2 else 'base'
assert model_name in {'base', 'small'}
model = stable_whisper.load_model(
    str(root / 'runtime/models/base.pt') if model_name == 'base' else model_name,
    device='cuda', download_root=str(root / 'diagnostic-models'))
source = (root / 'source.txt').read_text(encoding='utf-8-sig')
start, end = 1655760, 1685060
audio = root / 'failed-window.wav'
subprocess.run([str(shared / 'bin/ffmpeg.exe'), '-hide_banner', '-loglevel', 'error', '-y',
    '-ss', str(start / 1000), '-i', str(root / 'audio.mp3'), '-t', str((end-start)/1000),
    '-vn', '-ac', '1', '-ar', '16000', str(audio)], check=True)
original = source[30208:30644]
result = model.transcribe(str(audio), language='en', verbose=None, word_timestamps=False,
    regroup=False, condition_on_previous_text=False)
transcribed = ' '.join(s.text for s in result.segments)
print(json.dumps({'source_excerpt': original, 'audio_excerpt_asr': transcribed},ensure_ascii=False),flush=True)
report = []
for suppress_silence in (True, False):
    begun = time.monotonic()
    aligned = model.align_words(str(audio), [{'start':0.,'end':(end-start)/1000,'text':original}],
        'en', verbose=None, regroup=False, stream=True, suppress_silence=suppress_silence)
    timings = worker._result_timings(aligned)
    q = worker.assess_alignment(original, [t['text'] for t in timings])
    report.append({'suppress_silence':suppress_silence,'coverage':q.confidence,
        'longest_unmatched':q.longest_unmatched_run,'seconds':time.monotonic()-begun,
        'evidence':worker._result_word_evidence(aligned), 'timings':timings})
    print(json.dumps({k:v for k,v in report[-1].items() if k!='timings'}),flush=True)
(root / f'failed-window-probe-{model_name}.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
