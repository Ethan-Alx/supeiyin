"""Read-only replay of the reported local job. No model, synthesis, or publication."""
import json
import os
import sqlite3
import time
from pathlib import Path

from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline
from supeiyin.subtitles.service import parse_azure_timings

root = Path(os.environ['LOCALAPPDATA']) / 'com.inkforge.supeiyin/sidecar'
original_id = 'job_request_7882aebb570e1acf3802e516'
local_id = 'job_request_be091cc12d76c5e20e494f40'
local = root / 'jobs' / local_id
source = json.loads((local / 'source-document.json').read_text(encoding='utf-8'))['subtitle_text']
state = json.loads((local / 'scoped-repair.json').read_text(encoding='utf-8'))


def replay(label, timings, duration, expected):
    start = time.perf_counter()
    try:
        document = SubtitlePipeline().build(
            source_text=source, language='en-US', timings=timings,
            audio_duration_ms=duration, minimum_mapping_confidence=0.95,
        )
        result = {'outcome': 'completed', 'cues': len(document.cues),
                  'source_coverage': document.quality.source_coverage,
                  'overlaps': document.quality.overlap_count,
                  'word_splits': document.quality.word_split_count}
    except Exception as error:
        result = {'outcome': 'failed', 'error': type(error).__name__ + ': ' + str(error)}
    result.update(label=label, anchors=len(timings), seconds=time.perf_counter() - start)
    print(json.dumps(result, ensure_ascii=False))
    assert result['outcome'] == expected, result
    if expected == 'failed':
        assert 'missing source words with no available time' in result['error'], result
    else:
        assert result['source_coverage'] == 1 and result['overlaps'] == 0, result


for key, expected in [('original_timings', 'failed'), ('timings', 'completed')]:
    replay(key, [RawTiming(**row) for row in state['state'][key]],
           state['identity']['audio_duration_ms'], expected)

connection = sqlite3.connect((root / 'jobs.db').as_uri() + '?mode=ro', uri=True)
try:
    rows = connection.execute(
        'select sequence,duration_ms from chunks where job_id=? order by sequence',
        (original_id,),
    ).fetchall()
finally:
    connection.close()
assert len(rows) == 6
timings = []
offset = 0
for sequence, duration in rows:
    path = root / 'jobs' / original_id / 'chunks' / f'{sequence:04d}.word.json'
    timings.extend(parse_azure_timings(path, offset_ms=offset))
    offset += duration
replay('saved_azure', timings, offset, 'completed')
