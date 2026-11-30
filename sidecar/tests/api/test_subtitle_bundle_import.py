import asyncio
import json
import wave
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from supeiyin.api.app import create_app
from supeiyin.domain.models import SubtitleStatus
from supeiyin.engine.job_manager import JobManager
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.service import SubtitleService


def make_bundle(tmp_path, *, zipped=False, failed_entry=False):
    root = tmp_path / "results"
    root.mkdir()
    with wave.open(str(root / "0001.wav"), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(24000)
        stream.writeframes(b"\0\0" * 48000)
    (root / "0001.word.json").write_text(
        json.dumps(
            [
                {"Text": "Hello", "AudioOffset": 0, "Duration": 800},
                {"Text": "world.", "AudioOffset": 1000, "Duration": 800},
            ]
        ),
        encoding="utf-8",
    )
    (root / "0001.sentence.json").write_text(
        json.dumps(
            [
                {"Text": "Hello world.", "AudioOffset": 0, "Duration": 1800},
            ]
        ),
        encoding="utf-8",
    )
    (root / "summary.json").write_text(
        json.dumps(
            {
                "results": [
                    {
                        "status": "Succeeded",
                        "audioFileName": "0001.wav",
                        "wordBoundaryFileName": "0001.word.json",
                        "sentenceBoundaryFileName": "0001.sentence.json",
                        "contents": ['<speak><voice name="example">Hello world.</voice></speak>'],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    if failed_entry:
        summary_path = root / "summary.json"
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        summary["results"].insert(0, {"status": "Failed", "contents": ["Failed input."]})
        summary_path.write_text(json.dumps(summary), encoding="utf-8")
    if not zipped:
        return root
    archive = tmp_path / "results.zip"
    with zipfile.ZipFile(archive, "w") as target:
        for path in root.iterdir():
            target.write(path, f"results/{path.name}")
    return archive


@pytest.mark.parametrize("language,text", [
    ("en-US", "Hello world."), ("es-ES", "Hola mundo."),
    ("zh-CN", "你好世界。"), ("ja-JP", "こんにちは世界。"), ("ko-KR", "안녕하세요 세계."),
])
def test_style_and_prosody_wrappers_preserve_bundle_manuscript(tmp_path, language, text):
    from supeiyin.subtitles.bundle_import import load_bundle_entry

    folder = make_bundle(tmp_path)
    content = (f'<speak xmlns="http://www.w3.org/2001/10/synthesis" '
               f'xmlns:mstts="https://www.w3.org/2001/mstts" xml:lang="{language}">\n'
               f'<voice name="sample"><mstts:express-as style="1" role="0">\n'
               f'<prosody rate="-6%" pitch="0%">{text}</prosody>\n'
               '</mstts:express-as></voice>\n</speak>')
    (folder / "summary.json").write_text(json.dumps({"results": [{
        "status": "Succeeded", "audioFileName": "0001.wav",
        "wordBoundaryFileName": "0001.word.json", "contents": [content],
    }]}), encoding="utf-8")
    (folder / "0001.word.json").write_text(json.dumps([
        {"Text": text, "AudioOffset": 0, "Duration": 1800},
    ]), encoding="utf-8")
    (folder / "0001.sentence.json").unlink()
    bundle = tmp_path / "styled.zip"
    with zipfile.ZipFile(bundle, "w") as archive:
        for path in folder.iterdir():
            archive.write(path, path.name)
    entry = load_bundle_entry(bundle, "0")
    assert entry["can_relayout"]
    assert entry["source_origin"] == "summary_ssml"
    assert entry["_source_text"] == text
    assert entry["sentence_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("zero_index", [0, 1, 2])
async def test_word_only_zip_with_instant_words_publishes_without_model(tmp_path, zero_index):
    class NeverRun:
        async def run(self, *_args, **_kwargs):
            raise AssertionError("bundle import must not synthesize")

        async def align_job(self, **_kwargs):
            raise AssertionError("usable group boundaries must not run alignment")

    folder = make_bundle(tmp_path)
    words = [
        {"Text": "Hello", "AudioOffset": 0, "Duration": 600},
        {"Text": "brave", "AudioOffset": 600, "Duration": 600},
        {"Text": "world.", "AudioOffset": 1200, "Duration": 600},
    ]
    words[zero_index]["Duration"] = 0
    # Azure may emit instantaneous punctuation just after the next word starts.
    words.insert(1, {"Text": ",", "AudioOffset": 619, "Duration": 0})
    (folder / "0001.word.json").write_text(json.dumps(words), encoding="utf-8")
    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    summary["results"][0].pop("sentenceBoundaryFileName")
    summary["results"][0]["contents"] = ["Hello brave world."]
    (folder / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    (folder / "0001.sentence.json").unlink()
    bundle = tmp_path / "word-only.zip"
    with zipfile.ZipFile(bundle, "w") as archive:
        for path in folder.iterdir():
            archive.write(path, path.name)
    repository = Repository(tmp_path / "jobs.db")
    manager = JobManager(
        repository, rest_runner=NeverRun(), batch_runner=NeverRun(),
        jobs_root=tmp_path / "jobs",
        subtitle_service=SubtitleService(
            alignment_runner=NeverRun(), internal_root=tmp_path / "jobs",
        ),
    )
    try:
        app = create_app(repository=repository, session_token="test", job_manager=manager)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
            headers={"Authorization": "Bearer test"},
        ) as client:
            preview = await client.post(
                "/subtitle-imports/preview", json={"bundle_path": str(bundle)},
            )
            assert preview.status_code == 200, preview.text
            entry = preview.json()["entries"][0]
            assert entry["can_relayout"] and entry["sentence_count"] == 0
            created = await client.post("/subtitle-jobs", json={
                "display_name": "word-only", "language": "en-US",
                "timing_bundle_path": str(bundle), "bundle_entry_id": entry["entry_id"],
                "output_dir": str(tmp_path / "output"),
            })
            assert created.status_code == 201, created.text
        job = await asyncio.wait_for(manager.wait(created.json()["id"]), 10)
        assert job.subtitle_status == SubtitleStatus.COMPLETED, job.error_message
        assert "Hello brave world." in job.srt_path.read_text(encoding="utf-8")
        assert job.subtitle_quality["source_coverage"] == 1
        assert job.subtitle_quality["alignment_runtime"]["inference_executed"] is False
    finally:
        await manager.stop(grace_period_seconds=0)


@pytest.mark.parametrize("zipped", [False, True])
def test_bundle_preview_reads_known_word_boundaries_without_creating_jobs(tmp_path, zipped):
    bundle = make_bundle(tmp_path, zipped=zipped)
    repository = Repository(tmp_path / "jobs.db")
    client = TestClient(create_app(repository=repository, session_token="test"))
    response = client.post(
        "/subtitle-imports/preview",
        headers={"Authorization": "Bearer test"},
        json={"bundle_path": str(bundle)},
    )
    assert response.status_code == 200, response.text
    entry = response.json()["entries"][0]
    assert entry["entry_id"] == "0"
    assert entry["audio_name"] == "0001.wav"
    assert entry["source_origin"] == "summary_ssml"
    assert entry["source_preview"] == "Hello world."
    assert entry["timing_level"] == "word"
    assert entry["word_count"] == 2
    assert entry["sentence_count"] == 1
    assert entry["duration_ms"] == 2000
    assert entry["can_relayout"] is True
    assert len(entry["fingerprint"]) == 64
    assert repository.list_jobs() == []


@pytest.mark.parametrize("invalid_level", ["sentence", "word"])
def test_optional_sentence_overrun_does_not_reject_valid_word_timing(tmp_path, invalid_level):
    from supeiyin.subtitles.bundle_import import load_bundle_entry

    folder = make_bundle(tmp_path)
    boundary = folder / f"0001.{invalid_level}.json"
    data = json.loads(boundary.read_text(encoding="utf-8"))
    data[-1]["Duration"] = 2049 - data[-1]["AudioOffset"]
    boundary.write_text(json.dumps(data), encoding="utf-8")
    bundle = tmp_path / "overrun.zip"
    with zipfile.ZipFile(bundle, "w") as archive:
        for path in folder.iterdir():
            archive.write(path, path.name)
    client = TestClient(create_app(repository=Repository(tmp_path / "jobs.db"), session_token="test"))
    response = client.post("/subtitle-imports/preview",
        headers={"Authorization": "Bearer test"}, json={"bundle_path": str(bundle)})
    if invalid_level == "word":
        assert response.status_code == 422
        return
    assert response.status_code == 200, response.text
    entry = response.json()["entries"][0]
    assert entry["can_relayout"] and entry["timing_level"] == "word"
    assert entry["sentence_count"] == 0
    assert any("句级时间" in issue for issue in entry["issues"])
    loaded = load_bundle_entry(bundle, "0", expected_fingerprint=entry["fingerprint"])
    assert loaded["_sentence_timings"] == []
    assert len(loaded["_timings"]) == 2


@pytest.mark.parametrize(
    "damage",
    [
        "traversal",
        "duplicate",
        "timing_unit",
        "missing_audio",
        "directory_count",
        "compressed_bomb",
        "zip_link",
    ],
)
def test_bundle_preview_rejects_unsafe_or_inconsistent_input(tmp_path, damage):
    bundle = make_bundle(tmp_path)
    if damage == "timing_unit":
        (bundle / "0001.word.json").write_text(
            json.dumps(
                [
                    {"Text": "Hello", "AudioOffset": 10_000_000, "Duration": 5_000_000},
                ]
            ),
            encoding="utf-8",
        )
    elif damage == "missing_audio":
        (bundle / "0001.wav").unlink()
    elif damage == "directory_count":
        for index in range(2045):
            (bundle / f"extra-{index}.txt").touch()
    else:
        archive = tmp_path / "unsafe.zip"
        with zipfile.ZipFile(archive, "w") as target:
            for path in bundle.iterdir():
                target.write(path, path.name)
            if damage == "compressed_bomb":
                target.writestr(
                    "bomb.txt", b"a" * (2 * 1024 * 1024), compress_type=zipfile.ZIP_DEFLATED
                )
            elif damage == "zip_link":
                link = zipfile.ZipInfo("link")
                link.create_system = 3
                link.external_attr = 0o120777 << 16
                target.writestr(link, "../outside")
            else:
                target.writestr("../escape.txt" if damage == "traversal" else "SUMMARY.JSON", "{}")
        bundle = archive
    repository = Repository(tmp_path / "jobs.db")
    client = TestClient(create_app(repository=repository, session_token="test"))
    response = client.post(
        "/subtitle-imports/preview",
        headers={"Authorization": "Bearer test"},
        json={"bundle_path": str(bundle)},
    )
    assert response.status_code == 422, response.text
    assert repository.list_jobs() == []
    assert not (tmp_path / "escape.txt").exists()


@pytest.mark.parametrize("words", [("Another", "manuscript."), ("world.", "Hello")])
def test_bundle_preview_marks_mismatched_word_text_unusable_before_creation(tmp_path, words):
    bundle = make_bundle(tmp_path)
    (bundle / "0001.word.json").write_text(
        json.dumps([
            {"Text": words[0], "AudioOffset": 0, "Duration": 800},
            {"Text": words[1], "AudioOffset": 1000, "Duration": 800},
        ]), encoding="utf-8",
    )
    repository = Repository(tmp_path / "jobs.db")
    manager = JobManager(
        repository, rest_runner=object(), batch_runner=object(), jobs_root=tmp_path / "jobs"
    )
    client = TestClient(create_app(
        repository=repository, session_token="test", job_manager=manager
    ))
    headers = {"Authorization": "Bearer test"}
    response = client.post(
        "/subtitle-imports/preview", headers=headers, json={"bundle_path": str(bundle)}
    )
    assert response.status_code == 200, response.text
    entry = response.json()["entries"][0]
    assert entry["source_preview"] == "Hello world."
    assert entry["can_relayout"] is False
    assert any("原文" in issue for issue in entry["issues"])
    created = client.post("/subtitle-jobs", headers=headers, json={
        "display_name": "mismatched", "language": "en-US",
        "timing_bundle_path": str(bundle), "bundle_entry_id": "0",
        "output_dir": str(tmp_path / "output"),
    })
    assert created.status_code == 422, created.text
    assert repository.list_jobs() == []


def test_bundle_preview_rejects_punctuation_only_source(tmp_path):
    bundle = make_bundle(tmp_path)
    (bundle / "0001.word.json").write_text(json.dumps([
        {"Text": "...", "AudioOffset": 0, "Duration": 1800},
    ]), encoding="utf-8")
    repository = Repository(tmp_path / "jobs.db")
    client = TestClient(create_app(repository=repository, session_token="test"))
    response = client.post("/subtitle-imports/preview", headers={"Authorization": "Bearer test"},
                           json={"bundle_path": str(bundle), "input_text": "..."})
    assert response.status_code == 200, response.text
    entry = response.json()["entries"][0]
    assert entry["can_relayout"] is False
    assert any("原文" in issue for issue in entry["issues"])


@pytest.mark.parametrize("source,words", [
    ("你好，世界！", ("你好", "世界")),
    ("Hello, world!", ("HELLO", "world")),
    ("Qué tal?", ("Que\u0301", "tal")),
    ("今日は、晴れです。", ("今日は", "晴れです")),
    ("안녕하세요, 세상!", ("안녕하세요", "세상")),
    ("abcdefghijklmnopqrst.", ("abcdefghij", "klmnopqrsX")),
])
def test_bundle_preview_retains_tolerant_multilingual_text_pairing(tmp_path, source, words):
    bundle = make_bundle(tmp_path)
    (bundle / "0001.word.json").write_text(json.dumps([
        {"Text": words[0], "AudioOffset": 0, "Duration": 800},
        {"Text": words[1], "AudioOffset": 1000, "Duration": 800},
    ]), encoding="utf-8")
    repository = Repository(tmp_path / "jobs.db")
    client = TestClient(create_app(repository=repository, session_token="test"))
    response = client.post("/subtitle-imports/preview", headers={"Authorization": "Bearer test"},
                           json={"bundle_path": str(bundle), "input_text": source})
    assert response.status_code == 200, response.text
    entry = response.json()["entries"][0]
    assert entry["can_relayout"] is True, entry["issues"]
    assert entry["source_preview"] == source
    assert entry["acoustic_match_verified"] is False
    assert repository.list_jobs() == []


@pytest.mark.parametrize("contents", [
    '<speak><voice><sub alias="Hello">Different</sub> world.</voice></speak>',
    '<speak><voice><phoneme alphabet="ipa" ph="həloʊ">Hello</phoneme> world.</voice></speak>',
    '<speak><voice>Hello<break time="100ms"/> world.</voice></speak>',
    '<speak><voice><audio src="https://example.invalid/audio.wav"/>Hello world.</voice></speak>',
    '<!DOCTYPE speak [<!ENTITY greeting "Hello">]><speak>&greeting; world.</speak>',
])
def test_complex_ssml_requires_explicit_source_and_never_reconstructs_it_from_aliases(
    tmp_path, contents
):
    bundle = make_bundle(tmp_path)
    path = bundle / "summary.json"
    summary = json.loads(path.read_text(encoding="utf-8"))
    summary["results"][0]["contents"] = [contents]
    path.write_text(json.dumps(summary), encoding="utf-8")
    repository = Repository(tmp_path / "jobs.db")
    client = TestClient(create_app(repository=repository, session_token="test"))
    headers = {"Authorization": "Bearer test"}
    implicit = client.post(
        "/subtitle-imports/preview", headers=headers, json={"bundle_path": str(bundle)}
    )
    assert implicit.status_code == 200, implicit.text
    entry = implicit.json()["entries"][0]
    assert entry["can_relayout"] is False
    assert entry["source_origin"] == "source_required"
    assert entry["source_preview"] == ""
    explicit = client.post("/subtitle-imports/preview", headers=headers, json={
        "bundle_path": str(bundle), "input_text": "Hello world.",
    })
    assert explicit.status_code == 200, explicit.text
    entry = explicit.json()["entries"][0]
    assert entry["can_relayout"] is True
    assert entry["source_origin"] == "user_source"
    assert entry["source_preview"] == "Hello world."
    assert repository.list_jobs() == []


@pytest.mark.parametrize("empty_words", [False, True])
def test_sentence_only_preview_does_not_claim_word_precision_or_create_job(tmp_path, empty_words):
    bundle = make_bundle(tmp_path)
    if empty_words:
        (bundle / "0001.word.json").write_text("[]", encoding="utf-8")
    else:
        path = bundle / "summary.json"
        summary = json.loads(path.read_text(encoding="utf-8"))
        del summary["results"][0]["wordBoundaryFileName"]
        path.write_text(json.dumps(summary), encoding="utf-8")
    repository = Repository(tmp_path / "jobs.db")
    manager = JobManager(
        repository, rest_runner=object(), batch_runner=object(), jobs_root=tmp_path / "jobs"
    )
    client = TestClient(create_app(
        repository=repository, session_token="test", job_manager=manager
    ))
    headers = {"Authorization": "Bearer test"}
    response = client.post(
        "/subtitle-imports/preview", headers=headers, json={"bundle_path": str(bundle)}
    )
    assert response.status_code == 200, response.text
    entry = response.json()["entries"][0]
    assert entry["timing_level"] == "sentence"
    assert entry["sentence_count"] == 1
    assert entry["usable_word_count"] == 0
    assert entry["can_relayout"] is False
    assert any("句级时间" in issue for issue in entry["issues"])
    created = client.post("/subtitle-jobs", headers=headers, json={
        "display_name": "coarse", "language": "en-US",
        "timing_bundle_path": str(bundle), "bundle_entry_id": "0",
        "output_dir": str(tmp_path / "output"),
    })
    assert created.status_code == 422, created.text
    assert repository.list_jobs() == []


@pytest.mark.parametrize("change", ["source", "boundary", "audio", "entry"])
def test_bundle_create_rejects_stale_preview_without_accepting_job(tmp_path, change):
    bundle = make_bundle(tmp_path)
    repository = Repository(tmp_path / "jobs.db")
    manager = JobManager(
        repository, rest_runner=object(), batch_runner=object(), jobs_root=tmp_path / "jobs"
    )
    client = TestClient(
        create_app(repository=repository, session_token="test", job_manager=manager)
    )
    headers = {"Authorization": "Bearer test"}
    entry = client.post(
        "/subtitle-imports/preview", headers=headers, json={"bundle_path": str(bundle)}
    ).json()["entries"][0]
    payload = {
        "display_name": "import",
        "language": "en-US",
        "timing_bundle_path": str(bundle),
        "bundle_entry_id": "0",
        "bundle_fingerprint": entry["fingerprint"],
        "output_dir": str(tmp_path / "output"),
    }
    if change == "source":
        payload["input_text"] = "Changed manuscript."
    elif change == "boundary":
        path = bundle / "0001.word.json"
        words = json.loads(path.read_text(encoding="utf-8"))
        words[1]["AudioOffset"] = 1100
        path.write_text(json.dumps(words), encoding="utf-8")
    elif change == "audio":
        with (bundle / "0001.wav").open("r+b") as stream:
            stream.seek(100)
            stream.write(b"\x01\x01")
    else:
        payload["bundle_entry_id"] = "1"
    response = client.post("/subtitle-jobs", headers=headers, json=payload)
    assert response.status_code == 422, response.text
    assert repository.list_jobs() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("zipped", [False, True])
@pytest.mark.parametrize("source_text", [None, "Hello\r\nworld."])
@pytest.mark.parametrize("failed_entry", [False, True])
async def test_bundle_creation_publishes_srt_without_model_or_tts_and_is_idempotent(
    tmp_path, zipped, source_text, failed_entry
):
    bundle = make_bundle(tmp_path, zipped=zipped, failed_entry=failed_entry)
    repository = Repository(tmp_path / "jobs.db")

    class NeverRun:
        def candidate_identity(self):
            raise AssertionError("external timings must not scan local model weights")

        async def run(self, *_args):
            raise AssertionError("bundle import must not synthesize")

        async def align_job(self, **_kwargs):
            raise AssertionError("bundle import must not load an alignment model")

    jobs_root = tmp_path / "jobs"
    manager = JobManager(
        repository,
        rest_runner=NeverRun(),
        batch_runner=NeverRun(),
        jobs_root=jobs_root,
        subtitle_service=SubtitleService(alignment_runner=NeverRun(), internal_root=jobs_root),
    )
    app = create_app(repository=repository, session_token="test", job_manager=manager)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer test"},
        ) as client:
            preview = await client.post(
                "/subtitle-imports/preview", json={"bundle_path": str(bundle)}
            )
            assert preview.status_code == 200, preview.text
            entries = preview.json()["entries"]
            if failed_entry:
                assert [entry["entry_id"] for entry in entries] == ["0", "1"]
                assert entries[0]["can_relayout"] is False
                assert entries[0]["issues"]
                assert entries[1]["audio_name"] == "0001.wav"
                assert entries[1]["can_relayout"] is True
            payload = {
                "display_name": "import",
                "language": "en-US",
                "timing_bundle_path": str(bundle),
                "bundle_entry_id": "1" if failed_entry else "0",
                "output_dir": str(tmp_path / "output"),
                "client_request_id": "bundle-test-001",
            }
            if source_text is not None:
                payload["input_text"] = source_text
            created = await client.post("/subtitle-jobs", json=payload)
            assert created.status_code == 201, created.text
            repeated = await client.post("/subtitle-jobs", json=payload)
            assert repeated.json()["id"] == created.json()["id"]
        result = await asyncio.wait_for(manager.wait(created.json()["id"]), 10)
        assert result.subtitle_status == SubtitleStatus.COMPLETED, result.error_message
        assert result.subtitle_source == "imported_azure_word_boundary"
        assert "Hello" in result.srt_path.read_text(encoding="utf-8")
        assert "world." in result.srt_path.read_text(encoding="utf-8")
        assert result.subtitle_quality["source_coverage"] == 1
        assert result.subtitle_quality["alignment_runtime"]["inference_executed"] is False
        assert repository.list_account_usage_events("local-subtitle", job_id=result.id) == []
        assert len(repository.list_jobs()) == 1
    finally:
        await manager.stop(grace_period_seconds=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["removed_bundle", "modified_manifest"])
async def test_bundle_restart_uses_owned_snapshot_and_checks_saved_timing_identity(
    tmp_path, damage
):
    class SimulatedExit(BaseException):
        pass

    class ExitAfterPreparation:
        async def generate(self, **_kwargs):
            raise SimulatedExit()

    class NeverRun:
        async def run(self, *_args):
            raise AssertionError("restart must not synthesize")

        async def align_job(self, **_kwargs):
            raise AssertionError("restart must reuse imported timings")

    bundle = make_bundle(tmp_path, zipped=True)
    repository = Repository(tmp_path / "jobs.db")
    jobs_root = tmp_path / "jobs"
    manager = JobManager(
        repository,
        rest_runner=NeverRun(),
        batch_runner=NeverRun(),
        jobs_root=jobs_root,
        subtitle_service=ExitAfterPreparation(),
    )
    app = create_app(repository=repository, session_token="test", job_manager=manager)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer test"},
    ) as client:
        created = await client.post(
            "/subtitle-jobs",
            json={
                "display_name": "resume",
                "language": "en-US",
                "timing_bundle_path": str(bundle),
                "bundle_entry_id": "0",
                "output_dir": str(tmp_path / "output"),
            },
        )
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    with pytest.raises(SimulatedExit):
        await manager.wait(job_id)
    prepared = repository.get_job(job_id)
    assert prepared.input_snapshot_path.is_file()
    await manager.stop(grace_period_seconds=0)
    bundle.unlink()
    if damage == "modified_manifest":
        manifest = jobs_root / job_id / "imported-timings.json"
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        payload["body"]["timings"][0]["text"] = "wrong"
        manifest.write_text(json.dumps(payload), encoding="utf-8")
    restarted = JobManager(
        repository,
        rest_runner=NeverRun(),
        batch_runner=NeverRun(),
        jobs_root=jobs_root,
        subtitle_service=SubtitleService(alignment_runner=NeverRun(), internal_root=jobs_root),
    )
    try:
        restarted.start()
        result = await asyncio.wait_for(restarted.wait(job_id), 10)
        if damage == "removed_bundle":
            assert result.subtitle_status == SubtitleStatus.COMPLETED, result.error_message
            assert "Hello world." in result.srt_path.read_text(encoding="utf-8")
        else:
            assert result.subtitle_status == SubtitleStatus.NEEDS_REPAIR
            assert "身份不一致" in result.error_message
        assert result.input_sha256 == prepared.input_sha256
        assert result.merged_path == prepared.merged_path
        assert repository.list_account_usage_events("local-subtitle", job_id=job_id) == []
    finally:
        await restarted.stop(grace_period_seconds=0)
