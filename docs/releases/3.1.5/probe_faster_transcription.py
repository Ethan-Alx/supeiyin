"""Isolated throughput/recognition probe; no product imports or published subtitles."""
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import sys
import time

root = Path(sys.argv[1])
audio = Path(sys.argv[2])
os.environ['HF_HOME'] = str(root / 'huggingface')
os.environ['HF_HUB_DISABLE_TELEMETRY'] = '1'
os.environ['HF_HUB_DISABLE_PROGRESS_BARS'] = '1'
library = Path(os.environ['LOCALAPPDATA']) / 'InkForgeSubtitleAligner/runtime/python_env/Lib/site-packages/torch/lib'
os.environ['PATH'] = str(library) + os.pathsep + os.environ['PATH']
dll_handle = os.add_dll_directory(str(library))
from faster_whisper import WhisperModel, BatchedInferencePipeline

begun = time.monotonic()
print(json.dumps({'stage':'loading_model','root':str(root)}),flush=True)
model = WhisperModel('base', device='cuda', compute_type='float16', download_root=str(root/'models'))
print(json.dumps({'stage':'model_ready','seconds':time.monotonic()-begun}),flush=True)
pipeline = BatchedInferencePipeline(model=model)
begun = time.monotonic()
segments, info = pipeline.transcribe(str(audio), language='en', batch_size=8, beam_size=5,
    word_timestamps=False, condition_on_previous_text=False)
rows = []
last = 0.
for item in segments:
    rows.append({'start':item.start,'end':item.end,'text':item.text})
    if time.monotonic()-last > 15:
        print(json.dumps({'stage':'transcribing','audio_seconds':item.end,
                          'elapsed_seconds':time.monotonic()-begun}),flush=True)
        last = time.monotonic()
report = {'seconds':time.monotonic()-begun,'audio_duration':info.duration,'segments':rows,
          'versions':{p:importlib.metadata.version(p) for p in ['faster-whisper','ctranslate2','onnxruntime']}}
(root/'transcription.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps({k:v for k,v in report.items() if k!='segments'}),flush=True)
