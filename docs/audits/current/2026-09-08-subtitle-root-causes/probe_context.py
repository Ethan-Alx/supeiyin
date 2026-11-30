import json
import os
from pathlib import Path
import subprocess

import stable_whisper

out = Path.cwd()/'output/subtitle-root-causes'
manifest = json.loads((out/'c7b9ac9c2c4af6624cb65bb4/manifest.json').read_text())
runtime = Path(os.environ['LOCALAPPDATA'])/'InkForgeSubtitleAligner/runtime'
subprocess.run([str(runtime.parent/'bin/ffmpeg.exe'), '-v','error','-y','-ss','1710',
                '-i',manifest[0]['audio'],'-t','45','-ac','1','-ar','16000',str(out/'context.wav')],check=True)
model = stable_whisper.load_model(str(runtime/'models/base.pt'), device='cuda')
result = model.transcribe(str(out/'context.wav'), language='en', word_timestamps=False,
                          condition_on_previous_text=False, verbose=None)
report = [{'start': s.start+1710,'end':s.end+1710,'text':s.text} for s in result.segments]
(out/'context-asr.json').write_text(json.dumps(report),encoding='utf-8')
print(json.dumps(report))
