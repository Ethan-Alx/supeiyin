"""Read real audio into isolated temp outputs; never write to the installed app."""
import json, os, subprocess, tempfile, time, sys
from pathlib import Path
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline
ROOT = Path(__file__).resolve().parents[3]
coarse = '--coarse' in sys.argv
local = Path(os.environ['LOCALAPPDATA'])
runtime = local / 'InkForgeSubtitleAligner/runtime'
job = local / 'com.inkforge.supeiyin/sidecar/jobs/job_request_be091cc12d76c5e20e494f40'
source = json.loads((job / 'source-document.json').read_text('utf-8'))['subtitle_text']
audio = Path('D:/速配音输出/BossLove_9_6_04_Stranger_FakeFiance_ChicagoMafiaBoss_full.mp3')
with tempfile.TemporaryDirectory(prefix='supeiyin-311-acoustic-') as folder:
    temp = Path(folder)
    clip = temp / 'window.wav'
    subprocess.run([str(local / 'InkForgeSubtitleAligner/bin/ffmpeg.exe'), '-v', 'error', '-ss', '831.1', '-i', str(audio), '-t', '5.3', '-ar', '16000', '-ac', '1', str(clip)], check=True)
    manifest = temp / 'manifest.json'
    manifest.write_text(json.dumps([{'sequence': 1, 'window_id': 0 if coarse else 1, 'audio': str(clip), 'text': source[14266:14352], 'duration_ms': 5300}], ensure_ascii=False), encoding='utf-8')
    env = os.environ.copy()
    env.pop('PYTHONPATH', None)
    env['PYTHONIOENCODING'] = 'utf-8'
    env['SUPEIYIN_ALIGNMENT_MODELS_DIR'] = str(runtime / 'models')
    env['PATH'] = str(local / 'InkForgeSubtitleAligner/bin') + os.pathsep + env.get('PATH', '')
    output = temp / 'output.json'
    started = time.perf_counter()
    with (temp / 'worker.log').open('w', encoding='utf-8') as log:
        result = subprocess.run([str(runtime / 'python_env/Scripts/python.exe'), '-B', str(ROOT / 'sidecar/supeiyin/alignment/worker.py'), '--manifest', str(manifest), '--out', str(output), '--model', 'base', '--language', 'en-US', '--profile', 'repair'], env=env, stdout=log, stderr=subprocess.STDOUT, timeout=300)
    evidence = {'version': '3.1.1', 'pipeline': SubtitlePipeline.version, 'case': 'coarse relocalization' if coarse else 'reported failure expanded window', 'audio_range_ms': [831100,836400], 'source_range': [14266,14352], 'worker_exit': result.returncode, 'wall_seconds': round(time.perf_counter()-started,3)}
    if result.returncode:
        evidence['error_tail'] = (temp/'worker.log').read_text('utf-8')[-3500:]
    else:
        payload=json.loads(output.read_text('utf-8'))
        evidence['runtime']=payload['runtime']
        evidence['details']=payload['details']
        try:
            document=SubtitlePipeline().build(source_text=source[14266:14352],language='en-US',timings=[RawTiming(**t) for t in payload['timings']],audio_duration_ms=5300)
            evidence.update(outcome='completed',source_coverage=document.quality.source_coverage,hard_issues=document.quality.hard_issue_count,cues=len(document.cues))
        except Exception as exc:
            evidence.update(outcome='failed',error=str(exc))
    (ROOT/'docs/releases/3.1.1'/('real-audio-relocate.json' if coarse else 'real-audio-repair.json')).write_text(json.dumps(evidence,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(evidence,ensure_ascii=False))
