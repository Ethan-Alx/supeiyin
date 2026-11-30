"""Read-only capture of the failing c7 window; writes only isolated probe files."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

root = Path(os.environ['LOCALAPPDATA']) / 'com.inkforge.supeiyin/sidecar'
job_id = 'job_request_c7b9ac9c2c4af6624cb65bb4'
con = sqlite3.connect((root / 'jobs.db').as_uri() + '?mode=ro', uri=True)
con.row_factory = sqlite3.Row
row = dict(con.execute('select * from jobs where id=?', (job_id,)).fetchone())
source = (root / 'jobs' / job_id / 'input.txt').read_text(encoding='utf-8')
out = Path.cwd() / 'output/subtitle-root-causes'
out.mkdir(parents=True, exist_ok=True)
runtime = Path(os.environ['LOCALAPPDATA']) / 'InkForgeSubtitleAligner/runtime'
subprocess.run([str(runtime.parent / 'bin/ffmpeg.exe'), '-v', 'error', '-y',
                '-ss', '949.900', '-i', row['merged_path'], '-t', '14.880',
                '-ac', '1', '-ar', '16000', str(out / 'window.wav')], check=True)
import stable_whisper
model = stable_whisper.load_model(str(runtime / 'models/base.pt'), device='cuda')
reports = []
for suppress in [True, False, 'bounded']:
    started = time.perf_counter()
    result = (model.align_words(str(out / 'window.wav'),
                               [{'start': 0., 'end': 14.88, 'text': source[15516:15760]}],
                               'en', verbose=None, regroup=False, stream=True)
              if suppress == 'bounded' else model.align(str(out / 'window.wav'), source[15516:15760], 'en',
                         original_split=False, token_step=442, fast_mode=False,
                         stream=True, nonspeech_skip=None, verbose=None,
                         suppress_silence=suppress))
    data = result.to_dict()
    (out / f'window-{suppress}.json').write_text(json.dumps(data), encoding='utf-8')
    words = [w for s in data['segments'] for w in s['words']]
    reports.append({'suppress_silence': suppress, 'seconds': time.perf_counter()-started,
                    'count': len(words), 'instant': [w for w in words if w['end'] <= w['start']]})
(out / 'window-source.txt').write_text(source[15516:15760], encoding='utf-8')
print(json.dumps(reports, ensure_ascii=False))
