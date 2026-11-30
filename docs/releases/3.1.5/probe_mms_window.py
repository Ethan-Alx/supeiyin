"""Independent multilingual acoustic diagnostic; never publishes subtitles."""
import hashlib
import json
from pathlib import Path
import re
import sys
import time
import wave

import numpy as np
import torch
import torchaudio

root = Path(sys.argv[1])
cache = root / 'diagnostic-models/mms'
assert (cache / 'model.pt').is_file(), 'download model separately before inference'
bundle = torchaudio.pipelines.MMS_FA
begun = time.monotonic()
model = bundle.get_model(with_star=False, dl_kwargs={'model_dir': str(cache)}).to('cuda').eval()
source = (root / 'source.txt').read_text(encoding='utf-8-sig')[30208:30644]
words = re.findall(r"[A-Za-z]+(?:'[A-Za-z]+)?", source)
with wave.open(str(root / 'failed-window.wav')) as audio:
    rate = audio.getframerate()
    assert rate == 16000 and audio.getnchannels() == 1 and audio.getsampwidth() == 2
    samples = np.frombuffer(audio.readframes(audio.getnframes()), dtype=np.int16).astype(np.float32) / 32768
with torch.inference_mode():
    output, _ = model(torch.from_numpy(samples.copy())[None].to('cuda'))
    emissions = output[0].log_softmax(-1).cpu()
ratio = len(samples) / rate / emissions.shape[0]
results = []
for replacement in (None, 'banana', 'schau'):
    target = [replacement if replacement and w in {'Zhou', 'Zhu'} else w.lower() for w in words]
    spans = bundle.get_aligner()(emissions, bundle.get_tokenizer()(target))
    timings = [{'text': w, 'start': s[0].start * ratio, 'end': s[-1].end * ratio,
                'score': sum(float(c.score) for c in s) / len(s)} for w, s in zip(words, spans)]
    repeat = [t['score'] for t in timings if t['text'] in {'Zhou', 'Zhu'}]
    other = [t['score'] for t in timings if t['text'] not in {'Zhou', 'Zhu'}]
    results.append({'variant': replacement or 'original', 'words': len(timings),
                    'repeat_score_mean': float(np.mean(repeat)),
                    'nonrepeat_score_mean': float(np.mean(other)),
                    'repeat_words_below_0_1': sum(s < .1 for s in repeat), 'timings': timings})
report = {'seconds': time.monotonic() - begun,
          'model_sha256': hashlib.sha256((cache / 'model.pt').read_bytes()).hexdigest(),
          'variants': results}
(root / 'mms-window-probe.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
print(json.dumps({**report, 'variants': [{k: v for k, v in r.items() if k != 'timings'} for r in results]}))
