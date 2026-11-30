"""Isolated acoustic evidence, not a subtitle generator or source replacement."""
import json
import os
from pathlib import Path
import sys
import torch
import whisper
import stable_whisper

root = Path(sys.argv[1])
shared = Path(os.environ['LOCALAPPDATA']) / 'InkForgeSubtitleAligner'
os.environ['PATH'] = str(shared / 'bin') + os.pathsep + os.environ['PATH']
audio = whisper.load_audio(str(root / 'failed-window.wav'))
model = stable_whisper.load_model(str(root / 'diagnostic-models/small.pt'), device='cuda')
report = []
for label, start, end in [('whole', 0, 29.3), ('prefix', 0, 7), ('repeat', 8, 27)]:
    samples = audio[int(start*16000):int(end*16000)]
    mel = whisper.log_mel_spectrogram(whisper.pad_or_trim(samples)).to(model.device)
    _, probabilities = model.detect_language(mel)
    top = sorted(probabilities.items(), key=lambda p:p[1], reverse=True)[:5]
    text = model.transcribe(samples, language=top[0][0], verbose=None, word_timestamps=False,
        regroup=False, condition_on_previous_text=False, temperature=0)
    row = {'variant':label, 'top_languages':top, 'transcript':' '.join(s.text for s in text.segments)}
    report.append(row)
    print(json.dumps({'variant':label, 'top_languages':top}), flush=True)
(root / 'repeat-language-probe.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
