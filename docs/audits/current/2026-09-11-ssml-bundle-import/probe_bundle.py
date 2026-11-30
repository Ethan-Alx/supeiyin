"""Read-only field replay with timing supplied by the ZIP, never run a model."""
import json
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from supeiyin.subtitles.bundle_import import load_bundle_entry, preview_bundle
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline


def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    bundle = Path('C:/Users/30869/Desktop/results (16).zip')
    with zipfile.ZipFile(bundle) as archive:
        rows = json.loads(archive.read('summary.json'))['results']
    # Used only to simulate a manually supplied original manuscript before the
    # importer supports the observed transparent style/prosody wrappers.
    sources = [''.join(ET.fromstring(row['contents'][0]).itertext()).strip() for row in rows]
    for index, source in enumerate(sources):
        start = time.perf_counter()
        entry = load_bundle_entry(bundle, str(index), input_text=source)
        emit({'stage': 'selected_preview', 'entry': index,
              'seconds': time.perf_counter()-start, 'source_characters': entry['source_characters'],
              'duration_ms': entry['duration_ms'], 'timings': entry['usable_word_count']})
        start = time.perf_counter()
        try:
            document = SubtitlePipeline().build(
                source_text=entry['_source_text'], language='en-US',
                timings=[RawTiming(**v) for v in entry['_timings']],
                audio_duration_ms=entry['duration_ms'])
            emit({'stage': 'layout', 'entry': index, 'status':'completed',
                  'seconds': time.perf_counter()-start, 'cues': len(document.cues),
                  'coverage': document.quality.source_coverage})
        except ValueError as error:
            emit({'stage': 'layout', 'entry': index, 'status':'failed', 'error': str(error),
                  'seconds': time.perf_counter()-start})
    start = time.perf_counter()
    emit({'stage':'all_entries_preview_started'})
    result = preview_bundle(bundle, input_text=sources[0])
    emit({'stage':'all_entries_preview', 'seconds':time.perf_counter()-start,
          'entries':[{k:e[k] for k in ('entry_id','can_relayout','issues')}
                     for e in result['entries']]})
