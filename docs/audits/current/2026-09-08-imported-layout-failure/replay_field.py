"""Read user-supplied bundle; replay without changing any user artifacts."""
import json
import time
from pathlib import Path

from supeiyin.subtitles.bundle_import import load_bundle_entry
from supeiyin.subtitles.pipeline import (
    RawTiming, SubtitlePipeline, _starts_with_closing, _ends_with_opening,
)


class InspectPipeline(SubtitlePipeline):
    def _validate(self, **kwargs):
        bad = [c for c in kwargs['cues'] if
               _starts_with_closing(c.text, 'en') or _ends_with_opening(c.text, 'en')]
        print(json.dumps({'bad_cues': [
            {'sequence': c.sequence, 'text': c.text, 'source_start': c.source_start,
             'source_end': c.source_end, 'start_ms': c.start_ms, 'end_ms': c.end_ms,
             'context': kwargs['source_text'][max(0,c.source_start-60):c.source_end+60]}
            for c in bad[:12]]}, ensure_ascii=False))
        return super()._validate(**kwargs)


if __name__ == '__main__':
    bundle = Path('C:/Users/30869/Desktop/results (2).zip')
    for mode in ('summary', 'text'):
        options = {} if mode == 'summary' else {'input_path': Path(
            'C:/Users/30869/Desktop/My_Husband_Collapsed_in_Her_Apartment_Story.txt')}
        entry = load_bundle_entry(bundle, '0', **options)
        print(json.dumps({'mode': mode, **{k: entry[k] for k in (
            'source_characters', 'duration_ms', 'usable_word_count', 'source_sha256')}}))
        start = time.perf_counter()
        try:
            doc = InspectPipeline().build(source_text=entry['_source_text'], language='en-US',
                timings=[RawTiming(**v) for v in entry['_timings']],
                audio_duration_ms=entry['duration_ms'])
            print(json.dumps({'status':'completed', 'cues':len(doc.cues),
                'coverage':doc.quality.source_coverage,'hard_issues':doc.quality.hard_issue_count,
                'seconds':time.perf_counter()-start}))
        except ValueError as error:
            print(json.dumps({'status':'failed', 'error':str(error),
                'seconds':time.perf_counter()-start}))
