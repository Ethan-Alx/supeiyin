"""Replay fresh measured candidates through the product service and real local corrections.

The full-audio worker was measured separately by probe_first_pass.py. This replay
does not count that cached read as inference; total cost is reported separately.
"""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from types import SimpleNamespace
import uuid

from supeiyin.alignment.runner import AlignmentResult, LocalAlignmentRunner
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.pipeline import RawTiming
from supeiyin.subtitles.service import SubtitleGenerationError, SubtitleService


async def main():
    root = Path.cwd()
    local = Path(os.environ['LOCALAPPDATA'])
    data = local/'com.inkforge.supeiyin/sidecar'
    run = root/'output/subtitle-root-causes'/('service-'+uuid.uuid4().hex[:8])
    run.mkdir(parents=True)
    runtime_dir = run/'runtime'
    (runtime_dir/'models').mkdir(parents=True)
    shutil.copy2(local/'InkForgeSubtitleAligner/runtime/models/base.pt', runtime_dir/'models/base.pt')
    os.environ['SUPEIYIN_FFMPEG_PATH'] = str(local/'InkForgeSubtitleAligner/bin/ffmpeg.exe')

    class Runtime:
        def __init__(self):
            self.runtime_dir = runtime_dir

        def prepare(self, **kwargs):
            return SimpleNamespace(runtime_dir=runtime_dir,
                python_path=local/'InkForgeSubtitleAligner/runtime/python_env/Scripts/python.exe')

    for suffix in ['a4a0905ddf3613793defc4ab', 'c7b9ac9c2c4af6624cb65bb4']:
        if '--only-c7' in sys.argv and suffix.startswith('a4'):
            continue
        job_id = 'job_request_'+suffix
        con = sqlite3.connect((data/'jobs.db').as_uri()+'?mode=ro', uri=True)
        con.row_factory = sqlite3.Row
        job = Repository._job_from_row(con.execute('select * from jobs where id=?', (job_id,)).fetchone())
        chunks = [Repository._chunk_from_row(r) for r in con.execute(
            'select * from chunks where job_id=? order by sequence', (job_id,))]
        con.close()
        folder = run/'jobs'/job_id
        folder.mkdir(parents=True)
        for name in ['input.txt', 'source-document.json']:
            shutil.copy2(data/'jobs'/job_id/name, folder/name)
        job.input_path = job.input_snapshot_path = job.subtitle_source_path = folder/'input.txt'
        job.subtitle_quality = {}
        if '--repair' in sys.argv:
            job.subtitle_quality = {'recovery_plan': {'alignment_profile': 'repair'},
                                    'recovery_execution_id': uuid.uuid4().hex}
        job.output_dir = run/'artifacts'
        captured = root/'output/subtitle-root-causes'/suffix
        payload = json.loads((captured/'timings.json').read_text(encoding='utf-8'))

        class Runner(LocalAlignmentRunner):
            first = True

            async def align_job(self, **kwargs):
                if '--cold' not in sys.argv and self.first and not kwargs.get('repair_windows'):
                    self.first = False
                    return AlignmentResult(timings=tuple(RawTiming(**t) for t in payload['timings']),
                        source='local_forced_alignment', message='measured first-pass candidate',
                        details=tuple(payload['details']), runtime={'inference_executed': False})
                return await super().align_job(**kwargs)

        service = SubtitleService(alignment_runner=Runner(runtime_manager=Runtime()), internal_root=run/'jobs')
        events = []
        try:
            result = await service.generate(job=job, chunks=chunks, merged_path=job.merged_path,
                srt_path=folder/'verification.srt', force_local=True, progress_callback=events.append)
            report = {'outcome': 'passed', 'quality': result.quality}
        except SubtitleGenerationError as error:
            report = {'outcome': 'failed', 'error': str(error), 'quality': error.diagnostics}
        report['first_pass_seconds'] = (None if '--cold' in sys.argv else
            json.loads((captured/'report.json').read_text())['worker_seconds'])
        report['cold'] = '--cold' in sys.argv
        report['repair'] = '--repair' in sys.argv
        report['source_sha256'] = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in [
            Path('sidecar/supeiyin/alignment/worker.py'),
            Path('sidecar/supeiyin/subtitles/service.py'),
            Path('sidecar/supeiyin/subtitles/scoped_repair.py'),
        ]}
        report['job_id'] = job_id
        percents = [e['progress_percent'] for e in events]
        report['monotonic_progress'] = percents == sorted(percents)
        (folder/'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({'run': str(run), **{k:v for k,v in report.items() if k!='quality'}}, ensure_ascii=False), flush=True)


asyncio.run(main())
