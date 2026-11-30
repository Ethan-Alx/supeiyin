"""Exercise the four supplied failures through the frozen server's public API.

Seed two historical tasks in an isolated database; preserve the original timing
candidate identities. Import the other two via the actual ZIP endpoint.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import urllib.request
from zipfile import ZipFile

from local_subtitle_aligner.operation import start_owned_process
from supeiyin.domain.models import Chunk, ChunkStatus, Job, JobCreate, JobStatus, OutputFormat, SubtitleStatus, TtsMode, VoiceSettings
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.timing_store import TimingCandidateStore, file_sha256
from supeiyin.text.language_service import default_language_service
from supeiyin.text.splitter import split_text, SplitProfile


def main():
    repo_root = Path.cwd()
    evidence = Path(__file__).parent
    root = Path(tempfile.mkdtemp(prefix="supeiyin-316-frozen-cases-"))
    repository = Repository(root / "data/jobs.db")
    desktop = Path.home() / "Desktop"
    night = json.loads((evidence / "night22-current.json").read_text(encoding="utf-8"))
    imported = json.loads((evidence / "imported-cases-current.json").read_text(encoding="utf-8"))
    seeded = []
    for case, workspace, archive, prefix in [
        ("divorced", Path(imported[0]["workspace"]), "job_request_b6cbf1db0f08c573a36f4494/002.zip", "002"),
        ("night22", Path(night["workspace"]), "job_request_d7acdb80c5fb9105ad48713f/001.zip", "001"),
    ]:
        source = workspace / ("source.txt")
        text = source.read_text(encoding="utf-8")
        audio = workspace / "audio.mp3"
        with ZipFile(desktop / archive) as bundle:
            if case == "night22":
                name = "001/timing-candidates/1c7e08eb4525319724f3c4313c83e8c318a3e6b987f1c2e30eb04bde7b0ae8d2.json"
            else:
                name = next(n for n in bundle.namelist() if "/timing-candidates/" in n and n.endswith(".json") and not n.endswith("index.json"))
            candidate = json.loads(bundle.read(name))
        job = Job.new(JobCreate(display_name="frozen-" + case, mode=TtsMode.REST,
            language="zh-CN", account_id="isolated-synthesis", region="local", input_path=source,
            output_dir=root / "output" / case,
            voice=VoiceSettings(short_name="zh-CN-XiaoqiuNeural", output_format=OutputFormat.MP3_24K_160K)))
        job.input_snapshot_path = job.subtitle_source_path = source
        job.input_sha256 = hashlib.sha256(text.encode()).hexdigest()
        job.input_characters = len(text)
        job.merged_path = audio
        job.status = JobStatus.COMPLETED
        job.subtitle_requested = True
        job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
        job.subtitle_pipeline_version = "3.5.9"
        job.error_code = "SUBTITLE_GENERATION_FAILED"
        job.error_message = ("timing mapping confidence 0.9478 below required 0.9500" if case == "night22"
                             else "subtitle validation failed: dangling punctuation or quote")
        job.subtitle_source = job.subtitle_timing_source = candidate["provider"]
        job.subtitle_quality = {"timing_trust": {"level": "trusted"}}
        if case == "night22":
            job.subtitle_quality["mapping_failure"] = {"failure_kind": "low_mapping_confidence"}
            parts = split_text(text, SplitProfile.ZH_REST,
                boundary_graph=default_language_service.analyze(text, "zh-CN"))
            chunks = []
            for part, detail in zip(parts, candidate["details"], strict=True):
                chunk = Chunk.from_text(job.id, part.sequence, part.text, "historical-fixture")
                chunk.duration_ms = detail["duration_ms"]
                chunk.output_path = workspace / f"{part.sequence}.mp3"
                chunks.append(chunk)
        else:
            chunk = Chunk.from_text(job.id, 1, text, "historical-fixture")
            chunk.duration_ms = candidate["identity"]["audio_duration_ms"]
            chunk.output_path = audio
            chunks = [chunk]
        for chunk in chunks:
            chunk.status = ChunkStatus.COMPLETED
        job.total_chunks = job.completed_chunks = len(chunks)
        repository.create_job(job)
        repository.add_chunks(job.id, chunks)
        repository.save_job(job)
        TimingCandidateStore(root / "data/jobs" / job.id / "timing-candidates", {
            "source_sha256": job.input_sha256, "audio_sha256": file_sha256(audio),
            "language": "zh-CN", "audio_duration_ms": sum(c.duration_ms for c in chunks),
        }).save({k:v for k,v in candidate.items() if k not in {"identity", "mapping_rank"}})
        seeded.append((case, job.id))

    token = "isolated-316-four-cases"
    env = {**os.environ, "SUPEIYIN_SESSION_TOKEN": token,
        "SUPEIYIN_ALIGNMENT_RUNTIME_DIR": str(Path(os.environ["LOCALAPPDATA"]) / "Temp/supeiyin-315-long-w4u_t85a/runtime"),
        "SUPEIYIN_FFMPEG_PATH": str(Path(os.environ["LOCALAPPDATA"]) / "InkForgeSubtitleAligner/bin/ffmpeg.exe")}
    reports = []
    with (root / "stdout.log").open("w", encoding="utf-8") as stdout, (root / "stderr.log").open("w", encoding="utf-8") as stderr:
        process, owned = start_owned_process([str(repo_root / "packaging/sidecar/supeiyin-sidecar.exe"),
            "--data-dir", str(root / "data")], env=env, stdout=stdout, stderr=stderr,
            cwd=str(root), creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            ready = None
            deadline = time.monotonic() + 60
            while ready is None:
                assert process.poll() is None, "frozen server exited"
                assert time.monotonic() < deadline, "frozen startup timed out"
                for line in (root / "stdout.log").read_text(encoding="utf-8").splitlines():
                    try:
                        item = json.loads(line)
                        if item.get("event") == "listening":
                            ready = item
                    except ValueError:
                        pass
                time.sleep(.1)

            def request(path, payload=None):
                req = urllib.request.Request(f"http://127.0.0.1:{ready['port']}{path}",
                    data=json.dumps(payload).encode() if payload is not None else None,
                    headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=45) as response:
                    return json.loads(response.read())

            identity = request("/health/ready")["build_identity"]
            assert identity["product_version"] == "3.1.6"
            assert request("/diagnostics/alignment-runtime")["ready"]
            cases = [(name, f"/jobs/{job_id}/subtitles", {}) for name, job_id in seeded]
            for name, folder, archive, lang in [
                ("results1", "job_request_1811a7d908bdfc612d088010", "results (1).zip", "zh-CN"),
                ("results34", "job_request_aef280685d1a72f2eb669bdd", "results (34).zip", "en-US"),
            ]:
                cases.append((name, "/subtitle-jobs", {"display_name": "frozen-" + name,
                    "language": lang, "output_dir": str(root / "output" / name),
                    "timing_bundle_path": str(desktop / folder / archive), "bundle_entry_id": "0"}))
            for name, endpoint, payload in cases:
                started = time.monotonic()
                job = request(endpoint, payload)
                last = 0
                while job["subtitle_status"] not in {"completed", "needs_repair", "failed"}:
                    assert time.monotonic() - started < 900, "case timeout"
                    if time.monotonic() - last > 15:
                        print(json.dumps({"case":name, "status":job["subtitle_status"]}), flush=True)
                        last = time.monotonic()
                    time.sleep(.25)
                    job = request(f"/jobs/{job['id']}")
                quality = job.get("subtitle_quality") or {}
                result = {"case":name, "job_id":job["id"], "workspace":str(root),
                    "build_identity":identity, "seconds":round(time.monotonic()-started,3),
                    "status":job["subtitle_status"], "pipeline":job["subtitle_pipeline_version"],
                    "error":job.get("error_message"), "srt_path":job.get("srt_path"), "quality":quality}
                result["input_characters"] = job["input_characters"]
                reports.append(result)
                (evidence / "frozen-four-cases.json").write_text(json.dumps(reports,ensure_ascii=False,indent=2),encoding="utf-8")
                print(json.dumps({k:v for k,v in result.items() if k != "quality"},ensure_ascii=False),flush=True)
                assert job["subtitle_status"] == "completed", job.get("error_message")
                assert job["subtitle_pipeline_version"] == "3.6.0"
                assert quality["source_coverage"] == 1 and quality["hard_issue_count"] == 0
                assert quality["publication_passed"] is True
                assert job["input_characters"] == {"divorced":44470,"night22":20265,
                    "results1":26791,"results34":46373}[name]
                assert Path(job["srt_path"]).is_file()
                if name in {"divorced", "results1"}:
                    assert quality["alignment_runtime"]["inference_executed"] is False
            request("/lifecycle/shutdown", {})
            process.wait(timeout=45)
        finally:
            if owned is not None:
                owned.close()
            elif process.poll() is None:
                process.terminate()
            process.wait(timeout=10)


if __name__ == "__main__":
    main()
