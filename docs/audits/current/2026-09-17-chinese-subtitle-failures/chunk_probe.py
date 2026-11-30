"""Compare saved first REST chunk against a short excerpt in acoustic_probe."""
import dataclasses
import json
import os
from pathlib import Path
import time
from zipfile import ZipFile
from supeiyin.alignment.worker import _result_timings, _result_word_evidence, assess_alignment
from supeiyin.text.splitter import split_text, SplitProfile
from supeiyin.text.language_service import default_language_service

evidence = Path(__file__).with_name("acoustic-evidence.json")
prior = json.loads(evidence.read_text(encoding="utf-8"))
audio = Path(prior["temp_dir"]) / "chunk.mp3"
with ZipFile(Path.home() / "Desktop/job_request_d7acdb80c5fb9105ad48713f/001.zip") as z:
    source = json.loads(z.read("001/source-document.json"))["speech_text"]
chunks = split_text(source, SplitProfile.ZH_REST,
                    boundary_graph=default_language_service.analyze(source,"zh-CN"))
assert len(chunks) == 8
text = chunks[0].text
os.environ["PATH"] = str(Path(os.environ["LOCALAPPDATA"]) / "InkForgeSubtitleAligner/bin") + os.pathsep + os.environ["PATH"]
import stable_whisper
model = stable_whisper.load_model(str(Path.home() / ".cache/whisper/base.pt"), device="cuda")
results=[]
for name,changes in [("production_options",{}),("no_silence_adjustment",{"suppress_silence":False}),
                     ("no_paragraph_constraint",{"original_split":False})]:
    options=dict(original_split=True,token_step=100,fast_mode=False,stream=True,nonspeech_skip=5.0)
    options.update(changes)
    started=time.perf_counter()
    result=model.align(str(audio),text,"zh",verbose=None,**options)
    timings=_result_timings(result)
    item={"variant":name,"seconds":round(time.perf_counter()-started,3),
          "quality":dataclasses.asdict(assess_alignment(text,[t["text"] for t in timings])),
          "evidence":_result_word_evidence(result),
          "raw_words":[{"text":w.word,"start":w.start,"end":w.end} for s in result.segments for w in s.words],
          "filtered":timings}
    results.append(item)
    print(json.dumps({k:item[k] for k in ["variant","seconds","quality","evidence"]},ensure_ascii=False),flush=True)
Path(__file__).with_name("chunk-evidence.json").write_text(json.dumps({"chunk_lengths":[len(c.text) for c in chunks],
    "first_chunk_end":text[-60:],"results":results,"device":prior["device"]},ensure_ascii=False,indent=2),encoding="utf-8")
