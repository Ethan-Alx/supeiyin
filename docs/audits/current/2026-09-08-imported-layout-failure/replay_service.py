"""Full service/publication replay in a disposable directory, no live jobs."""
import asyncio
import hashlib
import json
import shutil
import tempfile
import time
import zipfile
from pathlib import Path

from supeiyin.domain.models import Chunk, Job, JobCreate, OutputFormat, TtsMode, VoiceSettings
from supeiyin.subtitles.bundle_import import load_bundle_entry
from supeiyin.subtitles.service import SubtitleService
from supeiyin.subtitles.timing_store import TimingCandidateStore, file_sha256


class NeverAlign:
    async def align_job(self, **kwargs):
        raise AssertionError('Usable imported word timing must not start acoustic alignment')


async def main():
    bundle = Path('C:/Users/30869/Desktop/results (2).zip')
    entry = load_bundle_entry(bundle, '0')
    with tempfile.TemporaryDirectory(prefix='supeiyin-layout-replay-') as temporary:
        root = Path(temporary)
        audio = root / 'audio.mp3'
        # The inspected member is copied to a fixed destination; archive names
        # never determine output paths, and no archive code is executed.
        with zipfile.ZipFile(bundle) as archive, archive.open('0001.mp3') as source:
            with audio.open('wb') as target:
                shutil.copyfileobj(source, target)
        source_path = root / 'source.txt'
        source_path.write_text(entry['_source_text'], encoding='utf-8')
        for repair in (False, True):
            job = Job.new(JobCreate(
                display_name='isolated imported layout', mode=TtsMode.REST,
                language='en-US', account_id='local-subtitle', region='local',
                voice=VoiceSettings(short_name='local-subtitle-only',
                                    output_format=OutputFormat.MP3_24K_160K),
                input_path=source_path, output_dir=root / 'output',
            ))
            chunk = Chunk.from_text(job.id, 1, entry['_source_text'], 'isolated')
            chunk.duration_ms = entry['duration_ms']
            chunk.output_path = audio
            TimingCandidateStore(root / job.id / 'timing-candidates', {
                'source_sha256': hashlib.sha256(entry['_source_text'].encode()).hexdigest(),
                'audio_sha256': file_sha256(audio), 'language': job.language,
                'audio_duration_ms': entry['duration_ms'],
            }).save({'provider': 'imported_azure_word_boundary', 'scope': 'job',
                     'timings': entry['_timings']})
            start = time.perf_counter()
            result = await SubtitleService(alignment_runner=NeverAlign(), internal_root=root).generate(
                job=job, chunks=[chunk], merged_path=audio,
                srt_path=root / f'{repair}.srt', relayout_only=repair,
            )
            assert result.srt_path.is_file()
            assert result.quality['source_coverage'] == 1
            assert result.quality['hard_issue_count'] == 0
            print(json.dumps({'repair':repair, 'source':result.source,
                'seconds':round(time.perf_counter()-start,3), 'srt_bytes':result.srt_path.stat().st_size,
                'coverage':result.quality['source_coverage'],
                'hard_issues':result.quality['hard_issue_count'],
                'inference_executed':result.quality['alignment_runtime']['inference_executed'],
                'cue_count':result.quality['cue_count']}, ensure_ascii=False))


if __name__ == '__main__':
    asyncio.run(main())
