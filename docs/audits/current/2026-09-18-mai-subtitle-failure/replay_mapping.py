"""Read-only reproduction using the supplied timing candidate archive."""
import json
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'sidecar'))
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline, TimingMappingError

with zipfile.ZipFile(sys.argv[1]) as archive:
    source = archive.read('input.txt').decode('utf-8-sig')
    name = next(n for n in archive.namelist() if n.startswith('timing-candidates/457ee'))
    candidate = json.loads(archive.read(name))
    start, end = 3878500, 3937600
    source_start, source_end = 70078, 71181
    timings = [RawTiming(t['text'], t['start_ms'] - start, t['end_ms'] - start)
               for t in candidate['timings']
               if t['end_ms'] > start and t['start_ms'] < end]
    try:
        SubtitlePipeline().build(
            source_text=source[source_start:source_end], language='en-US',
            timings=timings, audio_duration_ms=end - start,
            minimum_mapping_confidence=.95, maximum_unmatched_run=256,
        )
    except TimingMappingError as error:
        details = error.diagnostics
        assert details['failure_kind'] == 'unavailable_timing_gap', details
        window = details['repair_window']
        missing = source[source_start + window['source_start']:source_start + window['source_end']]
        assert missing == 'looked surprised. "That ', missing
        print(json.dumps({'reproduced': True, 'missing_text': missing, 'diagnostics': details}))
    else:
        raise AssertionError('The original failure no longer reproduces')
