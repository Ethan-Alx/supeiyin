import json,os,subprocess,time
from pathlib import Path
from supeiyin.subtitles.pipeline import SubtitlePipeline,RawTiming
root=Path.cwd();out=root/'output/a4-repair/fast-experiment';out.mkdir(parents=True,exist_ok=True)
worker=out/'worker.py';s=(root/'sidecar/supeiyin/alignment/worker.py').read_text('utf-8');s=s.replace('strategies = strategies[:1]','strategies = [("paragraph_token100_fast", {**strategies[0][1], "token_step": 100})]');worker.write_text(s,encoding='utf-8')
manifest=root/'output/a4-repair/983b330ae934/runtime/tooling/manifests/job_request_a4a0905ddf3613793defc4ab.chunks.json'
runtime=Path(os.environ['LOCALAPPDATA'])/'InkForgeSubtitleAligner/runtime';env=os.environ.copy();env.pop('PYTHONPATH',None);env['SUPEIYIN_ALIGNMENT_MODELS_DIR']=str(runtime/'models');env['PATH']=str(runtime.parent/'bin')+os.pathsep+env['PATH']
start=time.perf_counter()
with (out/'worker.log').open('w',encoding='utf-8') as log:
 result=subprocess.run([str(runtime/'python_env/Scripts/python.exe'),'-B',str(worker),'--manifest',str(manifest),'--out',str(out/'timings.json'),'--language','en-US','--profile','fast'],env=env,stdout=log,stderr=subprocess.STDOUT,timeout=600)
report={'exit':result.returncode,'seconds':time.perf_counter()-start}
if result.returncode==0:
 d=json.loads((out/'timings.json').read_text('utf-8'));report['details']=d['details'];source=json.loads(manifest.read_text('utf-8'))[0]['text']
 try:
  doc=SubtitlePipeline().build(source_text=source,language='en-US',timings=[RawTiming(**t) for t in d['timings']],audio_duration_ms=3091368)
  report.update(outcome='completed',coverage=doc.quality.source_coverage,cues=len(doc.cues))
 except Exception as e:report.update(outcome='failed',error=str(e))
(root/'docs/audits/current/2026-09-08-a4-repair-regression/fast-token100.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps({k:v for k,v in report.items() if k!='details'},ensure_ascii=False))
