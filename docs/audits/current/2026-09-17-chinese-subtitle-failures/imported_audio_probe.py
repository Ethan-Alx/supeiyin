"""Read-only acoustic check of anomalous original ZIP audio; existing model only."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
from zipfile import ZipFile

root=Path(tempfile.mkdtemp(prefix="supeiyin-imported-20260917-"))
ffmpeg=Path(os.environ["LOCALAPPDATA"])/"InkForgeSubtitleAligner/bin/ffmpeg.exe"
os.environ["PATH"]=str(ffmpeg.parent)+os.pathsep+os.environ["PATH"]
with ZipFile(Path.home()/"Desktop/job_request_aef280685d1a72f2eb669bdd/003.zip") as z:
    (root/"audio.mp3").write_bytes(z.read("003/imported-audio.mp3"))
subprocess.run([str(ffmpeg),"-v","error","-ss","1958","-i",str(root/"audio.mp3"),
    "-t","30","-ar","16000","-ac","1",str(root/"clip.wav")],check=True)
import whisper
model=whisper.load_model(str(Path.home()/".cache/whisper/base.pt"),device="cuda")
result=model.transcribe(str(root/"clip.wav"),language="en",temperature=0,condition_on_previous_text=False)
out={"temp_clip":str(root/"clip.wav"),"original_start_seconds":1958,
     "model":"base","language":"en","text":result["text"],
     "segments":[{k:s[k] for k in ["start","end","text"]} for s in result["segments"]],
     "limitation":"Independent ASR is supporting evidence, not a human listening verdict."}
Path(__file__).with_name("imported-audio-evidence.json").write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding="utf-8")
print(json.dumps(out,ensure_ascii=False))
