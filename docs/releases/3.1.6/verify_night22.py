"""Exercise real recovery from colleague timings, using owned isolated outputs."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from zipfile import ZipFile
from supeiyin.alignment.runner import LocalAlignmentRunner
from supeiyin.alignment.runtime import AlignmentRuntimeManager
from supeiyin.domain.models import Chunk,Job,JobCreate,VoiceSettings,OutputFormat,TtsMode
from supeiyin.subtitles.service import SubtitleService,SubtitleGenerationError,_compatible_alignment_identity
from supeiyin.subtitles.timing_store import TimingCandidateStore,file_sha256
from supeiyin.text.splitter import split_text,SplitProfile
from supeiyin.text.language_service import default_language_service


async def main():
    root=Path(tempfile.mkdtemp(prefix="supeiyin-316-night22-"))
    ffmpeg=Path(os.environ["LOCALAPPDATA"])/"InkForgeSubtitleAligner/bin/ffmpeg.exe"
    os.environ['SUPEIYIN_FFMPEG_PATH']=str(ffmpeg)
    with ZipFile(Path.home()/"Desktop/job_request_d7acdb80c5fb9105ad48713f/001.zip") as z:
        text=json.loads(z.read('001/source-document.json'))['subtitle_text']
        saved=json.loads(z.read('001/timing-candidates/1c7e08eb4525319724f3c4313c83e8c318a3e6b987f1c2e30eb04bde7b0ae8d2.json'))
        for i in range(1,9):(root/f'{i}.mp3').write_bytes(z.read(f'001/chunks/{i:04}.mp3'))
    source=root/'source.txt';source.write_text(text,encoding='utf-8')
    (root/'concat.txt').write_text(''.join(f"file '{i}.mp3'\n" for i in range(1,9)),encoding='utf-8')
    audio=root/'audio.mp3'
    subprocess.run([str(ffmpeg),'-v','error','-f','concat','-safe','0','-i',str(root/'concat.txt'),
                    '-c','copy',str(audio)],check=True)
    job=Job.new(JobCreate(display_name='night22 isolated recovery',mode=TtsMode.REST,language='zh-CN',
        account_id='recorded-synthesis',region='local',input_path=source,output_dir=root/'output',
        voice=VoiceSettings(short_name='zh-CN-XiaoqiuNeural',output_format=OutputFormat.MP3_24K_160K)))
    job.input_snapshot_path=source
    texts=split_text(text,SplitProfile.ZH_REST,boundary_graph=default_language_service.analyze(text,'zh-CN'))
    assert len(texts)==8
    chunks=[]
    for part,detail in zip(texts,saved['details'],strict=True):
        chunk=Chunk.from_text(job.id,part.sequence,part.text,'isolated')
        chunk.duration_ms=detail['duration_ms'];chunk.output_path=root/f'{part.sequence}.mp3'
        chunks.append(chunk)
    runner=LocalAlignmentRunner(runtime_manager=AlignmentRuntimeManager(
        Path(os.environ['LOCALAPPDATA'])/'Temp/supeiyin-315-long-w4u_t85a/runtime'),
        worker_path=Path('sidecar/supeiyin/alignment/worker.py').resolve())
    identity=runner.candidate_identity()
    store=TimingCandidateStore(root/'internal'/job.id/'timing-candidates',{
        'source_sha256':hashlib.sha256(text.encode()).hexdigest(),'audio_sha256':file_sha256(audio),
        'language':'zh-CN','audio_duration_ms':sum(c.duration_ms for c in chunks)})
    assert _compatible_alignment_identity(saved['alignment_identity'], identity)
    store.save({k:v for k,v in saved.items() if k not in ['identity','mapping_rank']})
    service=SubtitleService(alignment_runner=runner,internal_root=root/'internal')
    last=0
    def progress(event):
        nonlocal last
        if time.monotonic()-last>10:
            print(json.dumps({k:event.get(k) for k in ['stage','event','progress_percent','window_id']},ensure_ascii=False),flush=True)
            last=time.monotonic()
    start=time.monotonic()
    try:
        result=await service.generate(job=job,chunks=chunks,merged_path=audio,srt_path=root/'output/result.srt',progress_callback=progress)
        evidence={'completed':True,'quality':result.quality,'srt_path':str(result.srt_path)}
    except SubtitleGenerationError as error:
        evidence={'completed':False,'error':str(error),'quality':error.diagnostics}
    evidence.update(workspace=str(root),elapsed_seconds=round(time.monotonic()-start,3),
                    baseline_identity=saved['alignment_identity'],current_identity=identity)
    Path(__file__).with_name('night22-current.json').write_text(json.dumps(evidence,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in evidence.items() if k!='quality'},ensure_ascii=False),flush=True)


asyncio.run(main())
