"""Isolated CTC experiment; not production code and never publishes subtitles."""
import json
import re
import sys
import time
import wave
from pathlib import Path
import numpy as np
import torch
import torchaudio

root = Path(sys.argv[1])
bundle = torchaudio.pipelines.WAV2VEC2_ASR_BASE_960H
started = time.monotonic()
model = bundle.get_model(dl_kwargs={'model_dir':str(root / 'diagnostic-models')}).to('cuda').eval()
labels = bundle.get_labels()
vocabulary = {c:i for i,c in enumerate(labels)}
source = (root / 'source.txt').read_text(encoding='utf-8-sig')[30208:30644]
with wave.open(str(root / 'failed-window.wav')) as audio:
    rate = audio.getframerate()
    assert rate == 16000 and audio.getnchannels() == 1 and audio.getsampwidth() == 2
    samples = np.frombuffer(audio.readframes(audio.getnframes()), dtype=np.int16).astype(np.float32)/32768
words = re.findall(r"[A-Za-z]+(?:'[A-Za-z]+)?",source)
target = '|'.join(w.upper() for w in words)
assert set(target) <= set(vocabulary)
with torch.inference_mode():
    logits,_ = model(torch.from_numpy(samples.copy())[None].to('cuda'))
    emissions = logits.log_softmax(-1).cpu()
    alignment,scores = torchaudio.functional.forced_align(emissions,
        torch.tensor([[vocabulary[c] for c in target]],dtype=torch.int32), blank=0)
    spans = torchaudio.functional.merge_tokens(alignment[0], scores[0].exp(), blank=0)
assert len(spans) == len(target)
ratio = len(samples)/rate/emissions.shape[1]
cursor = 0
timings = []
for word in words:
    chars = spans[cursor:cursor+len(word)]
    timings.append({'text':word, 'start':chars[0].start*ratio,'end':chars[-1].end*ratio,
        'score':sum(float(c.score) for c in chars)/len(chars)})
    cursor += len(word)+1
greedy=[]
previous=0
for token in emissions.argmax(-1)[0].tolist():
    if token and token != previous:
        greedy.append(labels[token])
    previous=token
report = {'seconds':time.monotonic()-started,'word_count':len(words),
    'mean_word_score':float(np.mean([t['score'] for t in timings])),
    'median_word_score':float(np.median([t['score'] for t in timings])),
    'words_below_0_1':sum(t['score']<.1 for t in timings),
    'words_below_0_5':sum(t['score']<.5 for t in timings),
    'repeat_word_score':float(np.mean([t['score'] for t in timings if t['text'] in {'Zhou','Zhu'}])),
    'nonrepeat_word_score':float(np.mean([t['score'] for t in timings if t['text'] not in {'Zhou','Zhu'}])),
    'timings':timings,'greedy_transcript':''.join(greedy).replace('|',' ')}
(root / 'ctc-window-probe.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps({k:v for k,v in report.items() if k not in {'timings','greedy_transcript'}}),flush=True)
