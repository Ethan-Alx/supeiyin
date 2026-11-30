"""Join two distinct real ZIP recordings as an isolated >1h alignment fixture."""
import json
import os
import subprocess
import tempfile
import zipfile
from pathlib import Path
from supeiyin.subtitles.bundle_import import load_bundle_entry
from supeiyin.subtitles.timing_store import file_sha256

archive = Path.home() / 'Desktop/results (16).zip'
root = Path(tempfile.mkdtemp(prefix='supeiyin-315-long-fixture-'))
entries = [load_bundle_entry(archive,str(i)) for i in range(2)]
with zipfile.ZipFile(archive) as bundle:
    for i,entry in enumerate(entries):
        with (root / f'{i}.mp3').open('wb') as output:
            output.write(bundle.read(entry['audio_name']))
(root / 'source.txt').write_text('\n\n'.join(e['_source_text'] for e in entries),encoding='utf-8')
(root / 'concat.txt').write_text("file '0.mp3'\nfile '1.mp3'\n",encoding='utf-8')
ffmpeg = Path(os.environ['LOCALAPPDATA']) / 'InkForgeSubtitleAligner/bin/ffmpeg.exe'
subprocess.run([str(ffmpeg),'-hide_banner','-loglevel','error','-f','concat','-safe','0',
    '-i',str(root / 'concat.txt'),'-c','copy',str(root / 'audio.mp3')],check=True)
report = {'root':str(root),'duration_ms':sum(e['duration_ms'] for e in entries),
    'source_sha256':file_sha256(root/'source.txt'),'audio_sha256':file_sha256(root/'audio.mp3'),
    'archive_sha256':file_sha256(archive),'entries':[e['entry_id'] for e in entries],
    'purpose':'constructed long fixture from two distinct real recordings; no word timing passed to alignment'}
Path(__file__).with_name('long-fixture.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
print(json.dumps(report),flush=True)
