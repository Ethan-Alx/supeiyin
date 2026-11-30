"""Diagnostic wrapper: retain pre-filter model output in the isolated probe directory."""
import json
from pathlib import Path
import runpy
import sys

module = runpy.run_path(str(Path.cwd()/'sidecar/supeiyin/alignment/worker.py'))
original = module['_result_timings']
out = Path(sys.argv[sys.argv.index('--out')+1]).parent
seen = set()

def capture(result):
    if id(result) not in seen:
        seen.add(id(result))
        (out/f'raw-{len(seen)}.json').write_text(json.dumps(result.to_dict()), encoding='utf-8')
    return original(result)

original.__globals__['_result_timings'] = capture
raise SystemExit(module['main']())
