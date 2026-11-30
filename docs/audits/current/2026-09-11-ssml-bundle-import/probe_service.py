"""Exercise real import APIs and bounded local alignment in isolated storage."""
import asyncio
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

from supeiyin.alignment.runner import LocalAlignmentRunner
from supeiyin.api.app import create_app
from supeiyin.engine.job_manager import JobManager
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.service import SubtitleService


async def main():
    root = Path.cwd()
    shared = Path(os.environ['LOCALAPPDATA']) / 'InkForgeSubtitleAligner'
    os.environ['SUPEIYIN_FFMPEG_PATH'] = str(shared / 'bin/ffmpeg.exe')
    reports = []
    evidence = root / 'docs/audits/current/2026-09-11-ssml-bundle-import'
    with tempfile.TemporaryDirectory(prefix='supeiyin-ssml-replay-') as temporary:
        tmp = Path(temporary)
        runtime = tmp / 'runtime'
        (runtime / 'models').mkdir(parents=True)
        shutil.copy2(shared / 'runtime/models/base.pt', runtime / 'models/base.pt')

        class Runtime:
            runtime_dir = runtime

            def prepare(self, **kwargs):
                return SimpleNamespace(runtime_dir=runtime, python_path=(
                    shared / 'runtime/python_env/Scripts/python.exe'))

        calls = []

        class Runner(LocalAlignmentRunner):
            async def align_job(self, **kwargs):
                windows = kwargs.get('repair_windows')
                assert windows, 'must not align the complete imported audio'
                calls.append([dict(w) for w in windows])
                print(json.dumps({'event':'window_alignment', 'windows':calls[-1]}), flush=True)
                return await super().align_job(**kwargs)

        class NeverSynthesize:
            async def run(self, **kwargs):
                raise AssertionError('must never synthesize imported audio')

        repository = Repository(tmp / 'jobs.db')
        service = SubtitleService(alignment_runner=Runner(runtime_manager=Runtime()),
                                  internal_root=tmp / 'jobs')
        manager = JobManager(repository, rest_runner=NeverSynthesize(),
                             batch_runner=NeverSynthesize(), jobs_root=tmp / 'jobs',
                             subtitle_service=service)
        app = create_app(repository=repository, session_token='local-replay', job_manager=manager)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                base_url='http://local', headers={'Authorization':'Bearer local-replay'},
                timeout=60) as client:
                for index in range(3):
                    call_start = len(calls)
                    start = time.perf_counter()
                    response = await client.post('/subtitle-jobs', json={
                        'display_name':f'isolated-entry-{index}', 'language':'en-US',
                        'timing_bundle_path':'C:/Users/30869/Desktop/results (16).zip',
                        'bundle_entry_id':str(index), 'output_dir':str(tmp / 'output'),
                    })
                    assert response.status_code == 201, response.text
                    job = await asyncio.wait_for(manager.wait(response.json()['id']), 600)
                    quality = job.subtitle_quality or {}
                    report = {'entry':index,'status':str(job.subtitle_status.value),
                        'error':job.error_message,'seconds':round(time.perf_counter()-start,3),
                        'calls':calls[call_start:],'quality':quality}
                    reports.append(report)
                    print(json.dumps({k:v for k,v in report.items() if k!='quality'},
                                     ensure_ascii=False),flush=True)
                    (evidence / 'service-after.json').write_text(
                        json.dumps(reports,ensure_ascii=False,indent=2),encoding='utf-8')
        finally:
            await manager.stop(grace_period_seconds=0)
    assert all(r['status']=='completed' for r in reports), 'some field entries still failed'


if __name__ == '__main__':
    asyncio.run(main())
