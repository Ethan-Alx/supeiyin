"""Exercise the real frozen HTTP import path with the minimized field fixture."""
import json
import os
import subprocess
import tempfile
import time
import urllib.request
import wave
import zipfile
from pathlib import Path


def main():
    root = Path.cwd()
    fixture = json.loads((root / 'sidecar/tests/fixtures/imported-quote-layout.json').read_text(
        encoding='utf-8'))
    exe = root / 'packaging/sidecar/supeiyin-sidecar.exe'
    token = 'isolated-quote-regression'
    with tempfile.TemporaryDirectory(prefix='supeiyin-frozen-quote-') as temporary:
        tmp = Path(temporary)
        with (tmp / 'stdout.log').open('w', encoding='utf-8') as stdout, (
            tmp / 'stderr.log'
        ).open('w', encoding='utf-8') as stderr:
            process = subprocess.Popen(
                [str(exe), '--data-dir', str(tmp / 'data')], stdout=stdout, stderr=stderr,
                env={**os.environ, 'SUPEIYIN_SESSION_TOKEN': token},
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            try:
                deadline = time.monotonic() + 30
                ready = None
                while ready is None:
                    assert time.monotonic() < deadline, 'frozen startup timeout'
                    assert process.poll() is None, 'frozen process exited early'
                    for line in (tmp / 'stdout.log').read_text(encoding='utf-8').splitlines():
                        try:
                            item = json.loads(line)
                            if item.get('event') == 'listening':
                                ready = item
                        except ValueError:
                            pass
                    time.sleep(0.1)

                def request(path, data=None):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{ready['port']}{path}",
                        data=json.dumps(data).encode() if data is not None else None,
                        headers={'Authorization': f'Bearer {token}',
                                 'Content-Type': 'application/json'},
                    )
                    with urllib.request.urlopen(req, timeout=15) as response:
                        return json.loads(response.read())

                identity = request('/health/ready')['build_identity']
                folder = tmp / 'bundle'
                folder.mkdir()
                with wave.open(str(folder / '0001.wav'), 'wb') as audio:
                    audio.setnchannels(1)
                    audio.setsampwidth(2)
                    audio.setframerate(24000)
                    audio.writeframes(b'\0\0' * (fixture['duration_ms'] * 24))
                (folder / '0001.word.json').write_text(json.dumps([
                    {'Text': t['text'], 'AudioOffset': t['start_ms'],
                     'Duration': t['end_ms'] - t['start_ms']} for t in fixture['timings']
                ]), encoding='utf-8')
                (folder / 'summary.json').write_text(json.dumps({'results': [{
                    'status': 'Succeeded', 'audioFileName': '0001.wav',
                    'wordBoundaryFileName': '0001.word.json', 'contents': [fixture['source']],
                }]}), encoding='utf-8')
                bundle = tmp / 'bundle.zip'
                with zipfile.ZipFile(bundle, 'w') as archive:
                    for member in folder.iterdir():
                        archive.write(member, member.name)
                job = request('/subtitle-jobs', {
                    'display_name': 'frozen quote regression', 'language': 'en-US',
                    'timing_bundle_path': str(bundle), 'bundle_entry_id': '0',
                    'output_dir': str(tmp / 'output'), 'client_request_id': 'frozen-quote',
                })
                deadline = time.monotonic() + 30
                while job['subtitle_status'] not in {'completed', 'needs_repair', 'failed'}:
                    assert time.monotonic() < deadline, 'subtitle operation timeout'
                    time.sleep(0.1)
                    job = request(f"/jobs/{job['id']}")
                print(json.dumps({'build_identity': identity,
                    'subtitle_status': job['subtitle_status'],
                    'pipeline_version': job.get('subtitle_pipeline_version'),
                    'error': job.get('error_message')}, ensure_ascii=False))
                assert job['subtitle_status'] == 'completed', job.get('error_message')
                assert job['subtitle_pipeline_version'] == '3.5.4'
                quality = job['subtitle_quality']
                assert quality['source_coverage'] == 1
                assert quality['hard_issue_count'] == 0
                assert quality['alignment_runtime']['inference_executed'] is False
                assert Path(job['srt_path']).is_file()
                print('FROZEN_QUOTE_REGRESSION_PASSED')
            finally:
                # PyInstaller's Windows bootloader owns a child process;
                # terminate the owned tree before its parent PID disappears.
                if process.poll() is None:
                    subprocess.run(
                        ['taskkill', '/PID', str(process.pid), '/T', '/F'],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        check=False, creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


if __name__ == '__main__':
    main()
