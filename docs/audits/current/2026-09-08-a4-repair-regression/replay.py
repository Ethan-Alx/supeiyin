"""Replay the reported failed task in a separate database and output tree."""
import asyncio, json, os, shutil, sqlite3, sys, time, uuid
from pathlib import Path
from types import SimpleNamespace
from supeiyin.persistence.repository import Repository
from supeiyin.engine.job_manager import JobManager
from supeiyin.alignment.runner import LocalAlignmentRunner, AlignmentResult
from supeiyin.subtitles.service import SubtitleService
from supeiyin.subtitles.pipeline import SubtitlePipeline, RawTiming

ROOT=Path(__file__).resolve().parents[4]
EVIDENCE=Path(__file__).parent
JOB='job_request_a4a0905ddf3613793defc4ab'
async def main():
    local=Path(os.environ['LOCALAPPDATA'])
    original=local/'com.inkforge.supeiyin/sidecar'
    con=sqlite3.connect((original/'jobs.db').as_uri()+'?mode=ro',uri=True)
    con.row_factory=sqlite3.Row
    job=Repository._job_from_row(con.execute('select * from jobs where id=?',(JOB,)).fetchone())
    chunks=[Repository._chunk_from_row(row) for row in con.execute('select * from chunks where job_id=? order by sequence',(JOB,))]
    con.close()
    run=ROOT/'output/a4-repair'/uuid.uuid4().hex[:12]
    run.mkdir(parents=True)
    target=run/'jobs'/JOB;target.mkdir(parents=True)
    for name in ['source-document.json','input.txt']:
        shutil.copy2(original/'jobs'/JOB/name,target/name)
    job.input_path=job.input_snapshot_path=job.subtitle_source_path=target/'input.txt'
    job.output_dir=run/'artifacts'
    job.srt_path=None
    repository=Repository(run/'jobs.db');repository.create_job(job);repository.add_chunks(job.id,chunks)
    class Runtime:
        runtime_dir=run/'runtime'
        def prepare(self,**kwargs):
            return SimpleNamespace(runtime_dir=self.runtime_dir,python_path=local/'InkForgeSubtitleAligner/runtime/python_env/Scripts/python.exe')
    runtime=Runtime()
    class ReplayRunner(LocalAlignmentRunner):
        async def align_job(self, **kwargs):
            if ('--reuse-coarse' in sys.argv and not kwargs.get('repair_windows')
                    and kwargs['job'].subtitle_quality['recovery_plan']['alignment_profile']=='repair'):
                recorded=ROOT/'output/a4-repair/983b330ae934/jobs'/JOB/'timing-candidates/036d5b65283c14406cb3eadde0bef64e60d58b032c002644bb48f2c3a40a0426.json'
                d=json.loads(recorded.read_text('utf-8'))
                return AlignmentResult(timings=tuple(RawTiming(**t) for t in d['timings']),source='local_forced_alignment',message='Replay recorded full-audio coarse candidate',details=tuple(d['details']),runtime={'inference_executed':False,'recorded_candidate':str(recorded)})
            return await super().align_job(**kwargs)
    runner=ReplayRunner(runtime_manager=runtime,command_timeout_seconds=1800)
    service=SubtitleService(alignment_runner=runner,internal_root=run/'jobs')
    manager=JobManager(repository,rest_runner=None,batch_runner=None,jobs_root=run/'jobs',subtitle_service=service)
    plan=manager.preview_subtitle_recovery(job.id)
    print(json.dumps({'run':str(run),'executable':plan['executable'],'action':plan['required_action'],'strategy':plan['provider_strategy']},ensure_ascii=False),flush=True)
    (EVIDENCE/('plan-repair.json' if '--repair' in sys.argv else 'plan-before.json')).write_text(json.dumps(plan,ensure_ascii=False,indent=2),encoding='utf-8')
    assert plan['executable'], 'repair button is blocked before any second algorithm runs'
    if '--repair' not in sys.argv:return
    (runtime.runtime_dir/'models').mkdir(parents=True)
    for model in (local/'InkForgeSubtitleAligner/runtime/models').glob('base.pt'):
        shutil.copy2(model,runtime.runtime_dir/'models'/model.name)
    os.environ['SUPEIYIN_FFMPEG_PATH']=str(local/'InkForgeSubtitleAligner/bin/ffmpeg.exe')
    start=time.perf_counter()
    manager.rebuild_subtitles(job.id)
    result=await asyncio.wait_for(manager.wait(job.id),1800)
    report={'outcome':result.subtitle_status.value,'error':result.error_message,'seconds':time.perf_counter()-start,'pipeline':SubtitlePipeline.version,'reused_coarse_for_debug':'--reuse-coarse' in sys.argv,'srt_path':str(result.srt_path),'run':str(run),'quality':result.subtitle_quality}
    (EVIDENCE/('repair-from-recorded.json' if '--reuse-coarse' in sys.argv else 'full-repair-result.json')).write_text(json.dumps(report,ensure_ascii=False,indent=2,default=str),encoding='utf-8')
    print(json.dumps({k:v for k,v in report.items() if k!='quality'},ensure_ascii=False),flush=True)
    assert report['outcome']=='completed',report['error']
    assert result.subtitle_quality['source_coverage']==1
asyncio.run(main())
