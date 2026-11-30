"""Resume only an owned isolated probe, preserving previously measured timing work."""
import asyncio
import json
import os
from pathlib import Path
import sys
import time
import subprocess
import hashlib

from supeiyin.alignment.runner import LocalAlignmentRunner
from supeiyin.alignment.runtime import AlignmentRuntimeManager
from supeiyin.domain.models import Chunk, Job, JobCreate, OutputFormat, TtsMode, VoiceSettings
from supeiyin.subtitles.service import SubtitleService, SubtitleGenerationError


async def main():
    prior = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    root = Path(prior['workspace']).resolve()
    assert root.is_relative_to(Path(os.environ['TEMP']).resolve()) and root.name.startswith('supeiyin-315-long-')
    duration = int(sys.argv[2])
    current_worker = Path('sidecar/supeiyin/alignment/worker.py')
    assert hashlib.sha256(current_worker.read_bytes()).digest() == hashlib.sha256((root/'worker.py').read_bytes()).digest()
    base_python = Path(subprocess.check_output(['uv','python','find','3.11'],text=True).strip())
    (root/'runtime/python_env/pyvenv.cfg').write_text(
        f'home = {base_python.parent}\ninclude-system-site-packages = false\nversion = 3.11.15\n', encoding='utf-8')
    source = root / 'source.txt'
    audio = root / 'audio.mp3'
    os.environ['SUPEIYIN_FFMPEG_PATH'] = str(Path(os.environ['LOCALAPPDATA']) / 'InkForgeSubtitleAligner/bin/ffmpeg.exe')
    job = Job.new(JobCreate(display_name='isolated recovery verification', mode=TtsMode.REST,
        language='en-US', account_id='local-subtitle', region='local', input_path=source,
        output_dir=root / 'output', voice=VoiceSettings(short_name='en-US-JennyNeural',
        output_format=OutputFormat.MP3_24K_160K)))
    job.id = prior['job_id']
    job.input_snapshot_path = source
    job.subtitle_quality = {'recovery_plan': {'alignment_profile': 'repair'},
                            'recovery_execution_id': os.environ.get('SUPEIYIN_PROBE_EXECUTION_ID', 'isolated-second-algorithm-20260916')}
    chunk = Chunk.from_text(job.id, 1, source.read_text(encoding='utf-8-sig'), 'verification')
    chunk.duration_ms, chunk.output_path = duration, audio
    service = SubtitleService(alignment_runner=LocalAlignmentRunner(
        runtime_manager=AlignmentRuntimeManager(root / 'runtime'), worker_path=root / 'worker.py'),
        internal_root=root / 'internal')
    last = 0.
    def progress(event):
        nonlocal last
        if time.monotonic() - last > 10:
            print(json.dumps({k: event[k] for k in ('stage', 'event', 'progress_percent') if k in event}), flush=True)
            last = time.monotonic()
    begun = time.monotonic()
    try:
        result = await service.generate(job=job, chunks=[chunk], merged_path=audio,
            srt_path=root / 'output/second-algorithm-current.srt', force_local=True, progress_callback=progress)
        run = {'completed': True, 'quality': result.quality, 'srt_path': str(result.srt_path)}
    except SubtitleGenerationError as error:
        run = {'completed': False, 'error': str(error), 'quality': error.diagnostics}
    run['elapsed_seconds'] = round(time.monotonic() - begun, 3)
    report = {'workspace': str(root), 'job_id': job.id, 'profile': 'repair', 'reused_probe': sys.argv[1], 'runs': [run]}
    Path(sys.argv[3]).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: v for k, v in run.items() if k != 'quality'}), flush=True)


asyncio.run(main())
