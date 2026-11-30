"""Diagnostic only: compare a failed acoustic window with wider paired context."""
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
from supeiyin.subtitles.scoped_repair import ScopedRepair
from supeiyin.subtitles.pipeline import SubtitlePipeline, RawTiming

payload = json.loads(next(root.rglob('scoped-repair-c4588003fd773f5b-automatic.json')).read_text(encoding='utf-8'))
source = (root / 'source.txt').read_text(encoding='utf-8-sig')
state = payload['state']
original = state['windows'][0]['window']
repair = ScopedRepair(path=root / 'diagnostic-unused.json', identity={}, source_text=source,
    language='en-US', audio_duration_ms=5214288, windows=[original],
    baseline=[RawTiming(**t) for t in state['timings']], pipeline=SubtitlePipeline())
anchors = repair._context_anchors()
left = [a for a in anchors if a['source_end'] <= original['source_start']
        and a['audio_end_ms'] <= original['audio_start_ms']
        and a['audio_start_ms'] >= original['audio_start_ms'] - 20000]
right = [a for a in anchors if a['source_start'] >= original['source_end']
         and a['audio_start_ms'] >= original['audio_end_ms']
         and a['audio_end_ms'] <= original['audio_end_ms'] + 20000]
left = min(left, key=lambda a: a['audio_start_ms'])
right = max(right, key=lambda a: a['audio_end_ms'])
expanded = {**original, 'source_start': left['source_start'], 'source_end': right['source_end'],
            'audio_start_ms': left['audio_start_ms'], 'audio_end_ms': right['audio_end_ms']}
spec = importlib.util.spec_from_file_location('probe_worker', root / 'worker.py')
worker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = worker
spec.loader.exec_module(worker)
import stable_whisper
model = stable_whisper.load_model(str(root / 'runtime/models/base.pt'), device='cuda')
report = []
for label, window in [('original', original), ('expanded', expanded)]:
    start, end = window['audio_start_ms'], window['audio_end_ms']
    path = root / f'drift-{label}.wav'
    subprocess.run([str(shared / 'bin/ffmpeg.exe'), '-hide_banner', '-loglevel', 'error', '-y',
        '-ss', str(start / 1000), '-i', str(root / 'audio.mp3'), '-t', str((end-start)/1000),
        '-vn', '-ac', '1', '-ar', '16000', str(path)], check=True)
    text = source[window['source_start']:window['source_end']]
    begun = time.monotonic()
    result, quality, strategy = worker.align_chunk_adaptively(model, audio_path=str(path), source_text=text, language='en',
        profile='fast', bounded=True, audio_duration_seconds=(end-start)/1000)
    timings = worker._result_timings(result)
    row = {'variant': label, 'window': window, 'strategy': strategy,
           'coverage': quality.confidence, 'longest_unmatched': quality.longest_unmatched_run,
           'seconds': time.monotonic()-begun}
    try:
        SubtitlePipeline().build(source_text=text, language='en-US',
            timings=[RawTiming(**t) for t in timings], audio_duration_ms=end-start,
            minimum_mapping_confidence=.95, maximum_unmatched_run=256, warning_unmatched_run=64)
        row['pipeline_passed'] = True
    except ValueError as error:
        row.update(pipeline_passed=False, error=str(error))
    report.append(row)
    print(json.dumps(row), flush=True)
(root / 'drift-window-comparison.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
