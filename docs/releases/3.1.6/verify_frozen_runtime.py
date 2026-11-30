"""Validate the built executable with isolated jobs/runtime and real local audio."""
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.request
import urllib.error
import zipfile
from pathlib import Path
from contextlib import closing

from local_subtitle_aligner.operation import start_owned_process
from supeiyin.alignment.runtime import AlignmentRuntimeManager
from supeiyin.subtitles.bundle_import import load_bundle_entry


def main():
    root = Path.cwd()
    evidence = Path(__file__).parent
    shared = Path(os.environ['LOCALAPPDATA']) / 'InkForgeSubtitleAligner'
    archive = Path.home() / 'Desktop/job_request_aef280685d1a72f2eb669bdd/results (34).zip'
    token = 'isolated-frozen-subtitle-replay'
    reports = []
    with tempfile.TemporaryDirectory(prefix='supeiyin-frozen-316-') as directory:
        tmp = Path(directory)
        runtime = tmp / 'runtime'
        python_env = runtime / 'python_env'
        (python_env / 'Scripts').mkdir(parents=True)
        (python_env / 'Lib/site-packages').mkdir(parents=True)
        # Isolated launcher and writable runtime state; existing packages are
        # read through a .pth entry, with no junction or shared cache mutations.
        original = Path((root / 'docs/releases/3.1.5/managed-v2-root.txt').read_text(encoding='utf-8').strip()) / 'python_env'
        shutil.copy2(original / 'Scripts/python.exe', python_env / 'Scripts/python.exe')
        # The earlier probe's base interpreter was removed from Temp. Use an
        # existing matching CPython 3.11 only in this new isolated environment.
        base_python = Path(subprocess.check_output(
            ['uv', 'python', 'find', '3.11'], text=True).strip())
        (python_env / 'pyvenv.cfg').write_text(
            f'home = {base_python.parent}\ninclude-system-site-packages = false\nversion = 3.11.15\n',
            encoding='utf-8')
        (python_env / 'Lib/site-packages/verified-runtime.pth').write_text(
            str(original / 'Lib/site-packages') + '\n', encoding='utf-8')
        (runtime / 'models').mkdir()
        coarse_cache = Path('C:/Users/30869/AppData/Local/Temp/supeiyin-315-long-yimnb8r8/runtime/models')
        for cached in coarse_cache.glob('faster-base-*'):
            shutil.copytree(cached, runtime / 'models' / cached.name)
        (runtime / 'active-runtime.json').write_text(json.dumps({'previous_runtime': None}), encoding='utf-8')
        shutil.copy2(shared / 'runtime/models/base.pt', runtime / 'models/base.pt')
        status = AlignmentRuntimeManager(runtime).status()
        assert status.ready, status.message
        env = {**os.environ, 'SUPEIYIN_SESSION_TOKEN': token,
               'SUPEIYIN_ALIGNMENT_RUNTIME_DIR': str(runtime),
               'SUPEIYIN_FFMPEG_PATH': str(shared / 'bin/ffmpeg.exe')}
        with (tmp / 'stdout.log').open('w', encoding='utf-8') as stdout, (
            tmp / 'stderr.log'
        ).open('w', encoding='utf-8') as stderr:
            process, owned_job = start_owned_process(
                [str(root / 'packaging/sidecar/supeiyin-sidecar.exe'),
                 '--data-dir', str(tmp / 'data')], env=env, stdout=stdout, stderr=stderr,
                cwd=str(tmp), creationflags=subprocess.CREATE_NO_WINDOW,
            )
            ready = None
            try:
                deadline = time.monotonic() + 40
                while ready is None:
                    assert time.monotonic() < deadline, 'frozen startup timed out'
                    assert process.poll() is None, 'frozen process exited'
                    for line in (tmp / 'stdout.log').read_text(encoding='utf-8').splitlines():
                        try:
                            item = json.loads(line)
                            if item.get('event') == 'listening':
                                ready = item
                        except ValueError:
                            pass
                    time.sleep(0.1)

                def request(path, payload=None):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{ready['port']}{path}",
                        data=json.dumps(payload).encode() if payload is not None else None,
                        headers={'Authorization': f'Bearer {token}',
                                 'Content-Type': 'application/json'})
                    try:
                        with urllib.request.urlopen(req, timeout=30) as response:
                            return json.loads(response.read())
                    except urllib.error.HTTPError as exc:
                        exc.response_body = exc.read(1200).decode("utf-8")
                        print("HTTP_FAILURE", path, exc.code, exc.response_body, flush=True)
                        raise

                identity = request('/health/ready')['build_identity']
                assert identity['product_version'] == '3.1.6'
                runtime_status = request('/diagnostics/alignment-runtime')
                assert runtime_status['ready'] and not runtime_status['rollback_available']
                before = (python_env / 'Scripts/python.exe').read_bytes()
                try:
                    request('/diagnostics/alignment-runtime/rollback', {})
                    raise AssertionError('fresh runtime must not allow rollback')
                except urllib.error.HTTPError as error:
                    assert error.code == 409
                    assert json.loads(error.response_body)['detail']['error_code'] == 'runtime_rollback_unavailable'
                assert (python_env / 'Scripts/python.exe').read_bytes() == before
                print('FROZEN_EMPTY_BACKUP_REJECTED_WITHOUT_MOVING_RUNTIME', flush=True)
                # Verify the new frozen executable on a normal ZIP, standalone
                # audio/manuscript and concurrent restart recovery.
                for index in (5, 3):
                    payload = {'display_name': f'frozen-real-{index}', 'language': 'en-US',
                               'output_dir': str(tmp / 'out')}
                    if index == 5:
                        payload.update(timing_bundle_path=str(Path.home() / 'Desktop/job_request_1811a7d908bdfc612d088010/results (1).zip'), bundle_entry_id='0', language='zh-CN')
                    elif index < 3:
                        payload.update(timing_bundle_path=str(archive), bundle_entry_id=str(index))
                    elif index == 3:
                        # Independent audio+manuscript path: fresh job and no imported timing.
                        entry = load_bundle_entry(archive, '0')
                        with zipfile.ZipFile(archive) as bundle, (tmp / 'audio.mp3').open('wb') as out:
                            out.write(bundle.read('0001.mp3'))
                        payload.update(audio_path=str(tmp / 'audio.mp3'),
                                       input_text=entry['_source_text'])
                    else:
                        fixture = Path('C:/Users/30869/AppData/Local/Temp/supeiyin-315-long-fixture-i0wrudnj')
                        payload.update(audio_path=str(fixture / 'audio.mp3'),
                                       input_text=(fixture / 'source.txt').read_text(encoding='utf-8'))
                    started = time.monotonic()
                    job = request('/subtitle-jobs', payload)
                    deadline = started + 900
                    while job['subtitle_status'] not in {'completed', 'needs_repair', 'failed'}:
                        assert time.monotonic() < deadline, 'subtitle operation timed out'
                        time.sleep(0.25)
                        job = request(f"/jobs/{job['id']}")
                    quality = job.get('subtitle_quality') or {}
                    report = {'case': f'zip-{index + 1}' if index < 3 else (
                              '48-minute-audio-and-manuscript' if index == 3 else '87-minute-audio-and-manuscript' if index == 4 else 'normal-word-timing-zip'),
                              'build_identity': identity, 'status': job['subtitle_status'],
                              'seconds': round(time.monotonic() - started, 3),
                              'model_assets_prepared': True,
                              'pipeline': job.get('subtitle_pipeline_version'),
                              'error': job.get('error_message'), 'quality': quality}
                    reports.append(report)
                    (evidence / 'frozen-subtitles.json').write_text(
                        json.dumps(reports, ensure_ascii=False, indent=2), encoding='utf-8')
                    print(json.dumps({k: v for k, v in report.items() if k != 'quality'},
                                     ensure_ascii=False), flush=True)
                    assert job['subtitle_status'] == 'completed', job.get('error_message')
                    assert job['subtitle_pipeline_version'] == '3.6.0'
                    assert quality['source_coverage'] == 1
                    assert quality['hard_issue_count'] == 0
                    assert Path(job['srt_path']).is_file()
                    if index < 3:
                        repair = quality['imported_timing_repair']
                        assert repair['requested_audio_ms'] < 60_000
                        history = quality['alignment_runtime']['window_runtime_history']
                        assert sum(bool(w['runtime'].get('model_reused')) for w in history) == (
                            len(history) - 1)
                    elif index == 5:
                        assert job['subtitle_timing_source'] == 'imported_azure_word_boundary'
                    else:
                        assert job['subtitle_timing_source'] == 'local_forced_alignment'
                print('FROZEN_REAL_SUBTITLES_PASSED', flush=True)
                batch = [request('/subtitle-jobs', {
                    'display_name': f'frozen-restart-{i}', 'language': 'en-GB',
                    'output_dir': str(tmp / 'restart-out'),
                    'audio_path': str(tmp / 'audio.mp3'), 'input_text': entry['_source_text'],
                })['id'] for i in range(3)]
                deadline = time.monotonic() + 120
                while True:
                    states = [request(f'/jobs/{job_id}') for job_id in batch]
                    stages = [(j.get('subtitle_quality') or {}).get('alignment_progress', {}).get('stage')
                              for j in states]
                    if 'chunk_aligning' in stages and 'waiting_subtitle_slot' in stages:
                        break
                    assert time.monotonic() < deadline, ('batch did not reach active and queued', stages)
                    time.sleep(.2)
                print('FROZEN_BATCH_ACTIVE_AND_QUEUED', flush=True)
                request('/lifecycle/shutdown', {})
                process.wait(timeout=60)
                if owned_job is not None:
                    owned_job.close()
                    owned_job = None
                with closing(sqlite3.connect(tmp / 'data/jobs.db')) as connection:
                    durable = []
                    for job_id in batch:
                        row = connection.execute(
                            'SELECT subtitle_status,error_code,error_message,subtitle_quality_json FROM jobs WHERE id=?',
                            (job_id,)).fetchone()
                        quality = json.loads(row[3] or '{}')
                        durable.append({'id':job_id,'status':row[0],'error_code':row[1],
                                        'error':row[2],'quality_level':quality.get('quality_level'),
                                        'stage':(quality.get('alignment_progress') or {}).get('stage')})
                assert any(j['status'] == 'pending' for j in durable), durable
                assert all('by the user' not in (j['error'] or '') for j in durable), durable
                assert all(j['quality_level'] == 'interrupted' for j in durable if j['status']=='pending'), durable
                (evidence / 'frozen-restart.json').write_text(
                    json.dumps({'after_stop':durable},ensure_ascii=False,indent=2),encoding='utf-8')
                old_lines = len((tmp / 'stdout.log').read_text(encoding='utf-8').splitlines())
                process, owned_job = start_owned_process(
                    [str(root / 'packaging/sidecar/supeiyin-sidecar.exe'), '--data-dir',str(tmp / 'data')],
                    env=env, stdout=stdout, stderr=stderr,cwd=str(tmp), creationflags=subprocess.CREATE_NO_WINDOW)
                ready = None
                deadline = time.monotonic() + 45
                while ready is None:
                    assert process.poll() is None, 'restart exited'
                    assert time.monotonic() < deadline, 'restart startup timed out'
                    for line in (tmp / 'stdout.log').read_text(encoding='utf-8').splitlines()[old_lines:]:
                        try:
                            event=json.loads(line)
                            if event.get('event')=='listening': ready=event
                        except ValueError:
                            pass
                    time.sleep(.1)
                deadline=time.monotonic()+600
                while True:
                    states=[request(f'/jobs/{job_id}') for job_id in batch]
                    assert all(j['subtitle_status']!='needs_repair' for j in states), [j.get('error_message') for j in states]
                    if all(j['subtitle_status']=='completed' for j in states): break
                    assert time.monotonic()<deadline, 'batch recovery timed out'
                    time.sleep(.5)
                resumed=[{'id':j['id'],'status':j['subtitle_status'],'pipeline':j['subtitle_pipeline_version'],
                          'srt_exists':Path(j['srt_path']).is_file(),
                          'source_coverage':j['subtitle_quality']['source_coverage']} for j in states]
                assert all(j['srt_exists'] and j['source_coverage']==1 for j in resumed)
                (evidence / 'frozen-restart.json').write_text(
                    json.dumps({'build_identity':identity,'after_stop':durable,'after_restart':resumed},
                               ensure_ascii=False,indent=2),encoding='utf-8')
                print('FROZEN_BATCH_RESTART_PASSED', flush=True)
            finally:
                if owned_job is not None:
                    owned_job.close()
                elif process.poll() is None:
                    subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   cwd=str(tmp), creationflags=subprocess.CREATE_NO_WINDOW, check=False)
                process.wait(timeout=10)


if __name__ == '__main__':
    main()

