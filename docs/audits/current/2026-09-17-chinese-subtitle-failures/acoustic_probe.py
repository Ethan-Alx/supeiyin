"""Isolated 14.75-second probe, using already installed model/runtime only."""
import dataclasses
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from zipfile import ZipFile

from supeiyin.alignment.worker import _result_timings, _result_word_evidence, assess_alignment

root = Path(tempfile.mkdtemp(prefix="supeiyin-zh-20260917-"))
ffmpeg = Path(os.environ["LOCALAPPDATA"]) / "InkForgeSubtitleAligner/bin/ffmpeg.exe"
os.environ["PATH"] = str(ffmpeg.parent) + os.pathsep + os.environ["PATH"]
with ZipFile(Path.home() / "Desktop/job_request_d7acdb80c5fb9105ad48713f/001.zip") as z:
    (root / "chunk.mp3").write_bytes(z.read("001/chunks/0001.mp3"))
    text = json.loads(z.read("001/source-document.json"))["subtitle_text"]
text = "。".join(text.split("。")[:2]) + "。"
subprocess.run([str(ffmpeg), "-v", "error", "-i", str(root / "chunk.mp3"),
                "-t", "14.75", "-ar", "16000", "-ac", "1", str(root / "clip.wav")], check=True)
import stable_whisper
import torch
model = stable_whisper.load_model(str(Path.home() / ".cache/whisper/base.pt"), device="cuda")
results = []
for name, changes in [("production_options", {}), ("no_silence_adjustment", {"suppress_silence": False}),
                      ("smaller_token_step", {"token_step":25})]:
    options = dict(original_split=True, token_step=100, fast_mode=False, stream=True, nonspeech_skip=5.0)
    options.update(changes)
    started = time.perf_counter()
    result = model.align(str(root / "clip.wav"), text, "zh", verbose=None, **options)
    timings = _result_timings(result)
    words = [{"text": w.word, "start":w.start, "end":w.end} for s in result.segments for w in s.words]
    item = {"variant":name,"seconds":round(time.perf_counter()-started,3),
            "quality":dataclasses.asdict(assess_alignment(text,[t["text"] for t in timings])),
            "raw_words":words,"filtered":timings,"evidence":_result_word_evidence(result)}
    results.append(item)
    print(json.dumps({k:item[k] for k in ["variant","seconds","quality","evidence"]},ensure_ascii=False),flush=True)
output = {"source":text,"temp_dir":str(root),"device":torch.cuda.get_device_name(),"results":results,
          "limit":"Short excerpt, different GPU; not a full colleague-runtime reproduction"}
Path(__file__).with_name("acoustic-evidence.json").write_text(json.dumps(output,ensure_ascii=False,indent=2),encoding="utf-8")
