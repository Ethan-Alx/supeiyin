"""Measure published cue boundaries against website words; never feed reference to alignment."""
import json
from pathlib import Path
import re
import statistics
import sys
import zipfile
from supeiyin.subtitles.canonical import canonicalize_timing_text

archive = Path('C:/Users/30869/Desktop/results (16).zip')
reference_text = ''
reference_times = []
with zipfile.ZipFile(archive) as z:
    for name, offset in [('0001.word.json', 0), ('0002.word.json', 2586576)]:
        for word in json.loads(z.read(name)):
            text = canonicalize_timing_text(word['Text'])
            reference_text += text
            # This website ZIP also contains malformed multiword anchors.
            # They cannot act as word-level ground truth for accuracy claims.
            usable = (0 < word['Duration'] <= 3000 and len(text) <= 25
                      and not re.search(r'\s', word['Text'].strip()))
            reference_times.extend([(word['AudioOffset'] + offset,
                                     word['AudioOffset'] + word['Duration'] + offset,
                                     usable)] * len(text))

def millis(value):
    h, m, s, ms = map(int, re.split('[:,]', value))
    return ((h * 60 + m) * 60 + s) * 1000 + ms

cues = []
for block in re.split(r'\r?\n\s*\r?\n', Path(sys.argv[1]).read_text(encoding='utf-8-sig').strip()):
    lines = block.splitlines()
    start, end = lines[1].split(' --> ')
    cues.append((millis(start), millis(end), canonicalize_timing_text(' '.join(lines[2:]))))
actual = ''.join(c[2] for c in cues)
assert actual == reference_text, 'Reference and subtitle canonical texts differ; positional comparison invalid'
cursor = 0
rows = []
for i, (start, end, text) in enumerate(cues, 1):
    rs, re_ = reference_times[cursor][0], reference_times[cursor + len(text) - 1][1]
    rows.append({'cue': i, 'start_ms': start, 'end_ms': end, 'reference_start_ms': rs,
                 'reference_end_ms': re_, 'start_error_ms': start-rs, 'end_error_ms': end-re_,
                 'reference_usable': reference_times[cursor][2] and reference_times[cursor + len(text) - 1][2]})
    cursor += len(text)
usable_rows = [r for r in rows if r['reference_usable']]
errors = sorted(abs(r[k]) for r in usable_rows for k in ('start_error_ms', 'end_error_ms'))
report = {'method': 'Exact canonical text correspondence; each cue compared to its first/last reference word. Layout padding is included in error.',
          'cue_count': len(cues), 'eligible_reference_cues': len(usable_rows),
          'excluded_reference_cues': len(rows)-len(usable_rows),
          'median_absolute_boundary_error_ms': statistics.median(errors),
          'p95_absolute_boundary_error_ms': errors[int(len(errors)*.95)],
          'p99_absolute_boundary_error_ms': errors[int(len(errors)*.99)],
          'max_absolute_boundary_error_ms': max(errors),
          'cues_over_1000ms': sum(max(abs(r['start_error_ms']), abs(r['end_error_ms'])) > 1000 for r in usable_rows),
          'largest_errors': sorted(usable_rows, key=lambda r: max(abs(r['start_error_ms']), abs(r['end_error_ms'])), reverse=True)[:12]}
Path(sys.argv[2]).write_text(json.dumps(report, indent=2), encoding='utf-8')
print(json.dumps({k:v for k,v in report.items() if k != 'largest_errors'}))
