"""Evaluate fresh first-pass candidates against full publisher gates, without job mutation."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline

root = Path.cwd()
data = Path(os.environ['LOCALAPPDATA']) / 'com.inkforge.supeiyin/sidecar'
runtime = Path(os.environ['LOCALAPPDATA']) / 'InkForgeSubtitleAligner/runtime'
con = sqlite3.connect((data / 'jobs.db').as_uri() + '?mode=ro', uri=True)
con.row_factory = sqlite3.Row
for suffix in ['a4a0905ddf3613793defc4ab', 'c7b9ac9c2c4af6624cb65bb4']:
    job_id = 'job_request_' + suffix
    row = dict(con.execute('select * from jobs where id=?', (job_id,)).fetchone())
    source = (data / 'jobs' / job_id / 'input.txt').read_text(encoding='utf-8')
    out = root / 'output/subtitle-root-causes' / suffix
    out.mkdir(parents=True, exist_ok=True)
    duration = 3091368 if suffix.startswith('a4') else 3426327
    manifest = out / 'manifest.json'
    manifest.write_text(json.dumps([{'audio': row['merged_path'], 'text': source,
                                     'sequence': 1, 'duration_ms': duration}]), encoding='utf-8')
    env = os.environ.copy()
    env.pop('PYTHONPATH', None)
    env['PATH'] = str(runtime.parent/'bin') + os.pathsep + env['PATH']
    env['SUPEIYIN_ALIGNMENT_MODELS_DIR'] = str(runtime/'models')
    started = time.perf_counter()
    with (out/'worker.log').open('w', encoding='utf-8') as log:
        proc = subprocess.run([str(runtime/'python_env/Scripts/python.exe'), '-B',
                               str(Path(__file__).with_name('capture_worker.py')),
                               '--manifest', str(manifest), '--out', str(out/'timings.json'),
                               '--profile', 'fast', '--language', 'en-US'], env=env,
                              stdout=log, stderr=subprocess.STDOUT, timeout=900)
    report = {'job_id': job_id, 'worker_exit': proc.returncode,
              'worker_seconds': time.perf_counter()-started}
    if proc.returncode == 0:
        result = json.loads((out/'timings.json').read_text(encoding='utf-8'))
        report['details'] = result['details']
        try:
            document = SubtitlePipeline().build(source_text=source, language='en-US',
                timings=[RawTiming(**item) for item in result['timings']],
                audio_duration_ms=duration, minimum_mapping_confidence=.95,
                maximum_unmatched_run=256, warning_unmatched_run=64)
            report.update(outcome='passed', coverage=document.quality.source_coverage,
                          cues=len(document.cues))
        except Exception as error:
            report.update(outcome='failed', error=f'{type(error).__name__}: {error}')
    (out/'report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({k:v for k,v in report.items() if k!='details'}), flush=True)
