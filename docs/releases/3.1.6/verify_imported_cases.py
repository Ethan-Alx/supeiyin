"""Real service verification for three timestamp-backed colleague failures."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
from zipfile import ZipFile
from supeiyin.alignment.runner import LocalAlignmentRunner
from supeiyin.alignment.runtime import AlignmentRuntimeManager
from supeiyin.domain.models import Chunk,Job,JobCreate,VoiceSettings,OutputFormat,TtsMode
from supeiyin.subtitles.bundle_import import load_bundle_entry
from supeiyin.subtitles.service import SubtitleService,SubtitleGenerationError
from supeiyin.subtitles.timing_store import TimingCandidateStore,file_sha256


async def main():
    desktop=Path.home()/'Desktop'
    root=Path(tempfile.mkdtemp(prefix='supeiyin-316-imported-'))
    os.environ['SUPEIYIN_FFMPEG_PATH']=str(Path(os.environ['LOCALAPPDATA'])/'InkForgeSubtitleAligner/bin/ffmpeg.exe')
    results=[]
    for suffix,archive,prefix,language in [
        ('b6cbf1db0f08c573a36f4494','002.zip','002','zh-CN'),
        ('1811a7d908bdfc612d088010','results (1).zip',None,'zh-CN'),
        ('aef280685d1a72f2eb669bdd','003.zip','003','en-US')]:
        folder=desktop/('job_request_'+suffix);work=root/suffix;work.mkdir()
        audio=work/'audio.mp3';source=work/'source.txt'
        if prefix:
            with ZipFile(folder/archive) as z:
                text=json.loads(z.read(prefix+'/source-document.json'))['subtitle_text']
                candidate=json.loads(z.read(next(n for n in z.namelist() if '/timing-candidates/' in n
                    and n.endswith('.json') and not n.endswith('index.json'))))
                if prefix=='003':audio.write_bytes(z.read('003/imported-audio.mp3'))
                else:
                    import shutil
                    shutil.copyfile(folder/'离婚前夫_full.mp3',audio)
        else:
            entry=load_bundle_entry(folder/archive,'0')
            text=entry['_source_text']
            with ZipFile(folder/archive) as z:audio.write_bytes(z.read(entry['audio_name']))
            candidate={'provider':'imported_azure_word_boundary','scope':'job','timings':entry['_timings'],
                       'identity':{'audio_duration_ms':entry['duration_ms']}}
        source.write_text(text,encoding='utf-8')
        job=Job.new(JobCreate(display_name='isolated '+suffix,mode=TtsMode.REST,language=language,
            account_id='local-subtitle',region='local',input_path=source,output_dir=work/'output',
            voice=VoiceSettings(short_name='local-subtitle-only',output_format=OutputFormat.MP3_24K_160K)))
        job.input_snapshot_path=source
        if candidate['provider']=='imported_azure_word_boundary':
            job.subtitle_quality={'timing_bundle':{'entry_id':'0'}}
        chunk=Chunk.from_text(job.id,1,text,'isolated');chunk.output_path=audio
        chunk.duration_ms=candidate['identity']['audio_duration_ms']
        calls=[]
        class Runner(LocalAlignmentRunner):
            async def align_job(self,**request):
                calls.append({'windows':request.get('repair_windows'),'whole_document':request.get('whole_document')})
                assert suffix=='aef280685d1a72f2eb669bdd', 'normal timing must not invoke models'
                assert request.get('repair_windows') and not request.get('whole_document')
                return await super().align_job(**request)
        runner=Runner(runtime_manager=AlignmentRuntimeManager(Path(os.environ['LOCALAPPDATA'])/
            'Temp/supeiyin-315-long-w4u_t85a/runtime'),worker_path=Path('sidecar/supeiyin/alignment/worker.py').resolve())
        TimingCandidateStore(work/'internal'/job.id/'timing-candidates',{
            'source_sha256':hashlib.sha256(text.encode()).hexdigest(),'audio_sha256':file_sha256(audio),
            'language':language,'audio_duration_ms':chunk.duration_ms}).save({
                k:v for k,v in candidate.items() if k not in ['identity','mapping_rank']})
        last=0
        def progress(e):
            nonlocal last
            if time.monotonic()-last>10:
                print(json.dumps({'case':suffix,'stage':e.get('stage'),'event':e.get('event')},ensure_ascii=False),flush=True)
                last=time.monotonic()
        start=time.monotonic()
        try:
            result=await SubtitleService(alignment_runner=runner,internal_root=work/'internal').generate(
                job=job,chunks=[chunk],merged_path=audio,srt_path=work/'output/result.srt',progress_callback=progress)
            evidence={'completed':True,'quality':result.quality,'srt_path':str(result.srt_path)}
        except SubtitleGenerationError as error:
            evidence={'completed':False,'error':str(error),'quality':error.diagnostics}
        evidence.update(case=suffix,workspace=str(work),elapsed_seconds=round(time.monotonic()-start,3),alignment_calls=calls)
        results.append(evidence)
        Path(__file__).with_name('imported-cases-current.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps({k:v for k,v in evidence.items() if k not in ['quality','alignment_calls']},ensure_ascii=False),flush=True)


asyncio.run(main())
