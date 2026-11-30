"""Isolated source-build replay of the real 104-minute failure (no Azure)."""
import asyncio
import argparse
import hashlib
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

from supeiyin.alignment.runner import LocalAlignmentRunner
from supeiyin.alignment.runtime import AlignmentRuntimeManager
from supeiyin.domain.models import Chunk, Job, JobCreate, OutputFormat, TtsMode, VoiceSettings
from supeiyin.subtitles.service import SubtitleService, SubtitleGenerationError


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path)
    parser.add_argument('--audio', type=Path)
    parser.add_argument('--duration-ms', type=int, default=6251200)
    parser.add_argument('--report', default='long-audio-current.json')
    parser.add_argument('--first-only', action='store_true')
    parser.add_argument('--coarse-transcript', type=Path,
                        help='Diagnostic only: replay separately measured coarse ASR output')
    parser.add_argument('--runtime-dependencies', type=Path,
                        help='Additional read-only site-packages for an isolated runtime probe')
    parser.add_argument('--runtime-template', type=Path,
                        help='Use the interpreter and packages of this verified runtime together')
    parser.add_argument('--model-cache', type=Path,
                        help='Copy verified coarse model assets; never timing checkpoints')
    args = parser.parse_args()
    repo = Path.cwd()
    evidence = Path(__file__).parent
    root = Path(tempfile.mkdtemp(prefix="supeiyin-315-long-"))
    original_job = Path(os.environ["LOCALAPPDATA"]) / "com.inkforge.supeiyin/sidecar/jobs/job_request_674c9fdb0216fbc7bd91dfc8"
    shared = Path(os.environ["LOCALAPPDATA"]) / "InkForgeSubtitleAligner"
    runtime = root / "runtime"
    original = args.runtime_template / 'python_env' if args.runtime_template else shared / "runtime/python_env"
    python_env = runtime / "python_env"
    (python_env / "Scripts").mkdir(parents=True)
    (python_env / "Lib/site-packages").mkdir(parents=True)
    shutil.copy2(original / "Scripts/python.exe", python_env / "Scripts/python.exe")
    shutil.copy2(original / "pyvenv.cfg", python_env / "pyvenv.cfg")
    (python_env / "Lib/site-packages/existing-dependencies.pth").write_text(
        str(original / "Lib/site-packages") + "\n" + (
            str(args.runtime_dependencies.resolve()) + "\n" if args.runtime_dependencies else ""), encoding="utf-8")
    (runtime / "models").mkdir()
    shutil.copy2(shared / "runtime/models/base.pt", runtime / "models/base.pt")
    if args.model_cache:
        for cached in args.model_cache.glob('faster-base-*'):
            if cached.is_dir():
                shutil.copytree(cached, runtime / 'models' / cached.name)
    checked_runtime = AlignmentRuntimeManager(runtime).status()
    assert checked_runtime.ready, checked_runtime.message
    worker = root / "worker.py"
    shutil.copy2(repo / "sidecar/supeiyin/alignment/worker.py", worker)
    if args.coarse_transcript:
        # Only the isolated worker is changed. Raw ASR remains a locator;
        # the production relocation and subtitle pipeline retain source text.
        injected = '''
_measured_relocate_source = _relocate_source
def _relocate_source(model, audio_path, source_text, language, *, progress_callback=None, diagnostics=None):
    from types import SimpleNamespace
    class MeasuredTranscription:
        def transcribe(self, *args, **kwargs):
            data = json.loads(Path(COARSE_PATH).read_text(encoding="utf-8"))
            return SimpleNamespace(segments=[SimpleNamespace(**item) for item in data["segments"]])
    return _measured_relocate_source(MeasuredTranscription(), audio_path, source_text,
                                    language, progress_callback=progress_callback, diagnostics=diagnostics)

'''.replace('COARSE_PATH', repr(str(args.coarse_transcript.resolve())))
        code = worker.read_text(encoding='utf-8')
        marker = 'if __name__ == "__main__":'
        assert marker in code
        worker.write_text(code.replace(marker, injected + marker), encoding='utf-8')
    os.environ["SUPEIYIN_FFMPEG_PATH"] = str(shared / "bin/ffmpeg.exe")
    source_path, audio_path = root / "source.txt", root / "audio.mp3"
    shutil.copy2(args.source or original_job / "input.txt", source_path)
    shutil.copy2(args.audio or Path.home() / "Desktop/0002.mp3", audio_path)
    job = Job.new(JobCreate(display_name="isolated 104-minute verification", mode=TtsMode.REST,
        language="en-US", account_id="local-subtitle", region="local", input_path=source_path,
        output_dir=root / "output", voice=VoiceSettings(short_name="en-US-JennyNeural",
                                                      output_format=OutputFormat.MP3_24K_160K)))
    job.input_snapshot_path = source_path
    chunk = Chunk.from_text(job.id, 1, source_path.read_text(encoding="utf-8-sig"), "verification")
    chunk.duration_ms = args.duration_ms
    chunk.output_path = audio_path
    runner = LocalAlignmentRunner(runtime_manager=AlignmentRuntimeManager(runtime), worker_path=worker)
    service = SubtitleService(alignment_runner=runner, internal_root=root / "internal")
    report = {"workspace":str(root), "job_id":job.id,
              "worker_sha256":hashlib.sha256(worker.read_bytes()).hexdigest(), "runs":[]}
    if args.coarse_transcript:
        report['replayed_coarse_transcript'] = str(args.coarse_transcript.resolve())
    log = (root / "progress.jsonl").open("a", encoding="utf-8")
    last = 0.
    def progress(event):
        nonlocal last
        log.write(json.dumps(event, ensure_ascii=False) + "\n")
        log.flush()
        now = time.monotonic()
        if now-last >= 10 or event.get("stage") in {"strategy_completed", "strategy_failed"}:
            print(json.dumps({k:event[k] for k in ("stage","event","progress_percent","strategy_attempt") if k in event}), flush=True)
            last = now
    print(json.dumps({"isolated_workspace":str(root)}), flush=True)
    try:
        for mode in (("first",) if args.first_only else ("first", "repair")):
            if mode == "repair":
                job.subtitle_quality = {"recovery_plan":{"alignment_profile":"repair"},
                                        "recovery_execution_id":"isolated-repair"}
            started = time.monotonic()
            try:
                result = await service.generate(job=job, chunks=[chunk], merged_path=audio_path,
                    srt_path=root / "output" / f"{mode}.srt", force_local=True, progress_callback=progress)
                run = {"mode":mode,"completed":True,"quality":result.quality,"srt_path":str(result.srt_path)}
            except SubtitleGenerationError as error:
                run = {"mode":mode,"completed":False,"error":str(error),"quality":error.diagnostics}
            run["elapsed_seconds"] = round(time.monotonic()-started, 3)
            report["runs"].append(run)
            (evidence / args.report).write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
            print(json.dumps({k:v for k,v in run.items() if k!="quality"}),flush=True)
            if run["completed"]:
                break
    finally:
        log.close()


asyncio.run(main())
