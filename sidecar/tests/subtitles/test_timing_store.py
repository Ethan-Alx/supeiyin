from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

import supeiyin.subtitles.timing_store as timing_store
from supeiyin.subtitles.timing_store import TimingCandidateStore


def _save_in_process(root, index):
    store = TimingCandidateStore(root, {"audio_sha256": "audio"})
    return store.save({"scope": "job", "provider": f"process-{index}", "timings": []})


def test_processes_share_candidate_index_lock(tmp_path):
    with ProcessPoolExecutor(max_workers=4) as pool:
        saved = list(pool.map(_save_in_process, [tmp_path] * 12, range(12)))
    assert len(set(saved)) == 12
    assert len(list(TimingCandidateStore(tmp_path, {"audio_sha256": "audio"}).candidates())) == 12


def test_concurrent_candidate_saves_keep_all_committed_evidence(tmp_path):
    identity = {"audio_sha256": "audio", "source_sha256": "source"}
    start = Barrier(16)

    def save(index):
        store = TimingCandidateStore(tmp_path, identity)
        start.wait(timeout=10)
        return store.save({"scope": "job", "provider": f"provider-{index}", "timings": []})

    with ThreadPoolExecutor(max_workers=16) as pool:
        saved = list(pool.map(save, range(16)))
    assert len(set(saved)) == 16
    assert {item["provider"] for item in TimingCandidateStore(tmp_path, identity).candidates()} == {
        f"provider-{index}" for index in range(16)
    }


def test_candidate_retention_removes_evicted_payloads_and_preserves_other_files(tmp_path):
    store = TimingCandidateStore(tmp_path, {"audio_sha256": "audio"})
    (tmp_path / "unrelated.txt").write_text("keep", encoding="utf-8")
    for index in range(35):
        store.save({"scope": "job", "provider": f"provider-{index}", "timings": []})
    assert len(list(store.candidates())) == 32
    assert len([path for path in tmp_path.glob("*.json") if len(path.stem) == 64]) == 32
    assert (tmp_path / "unrelated.txt").read_text(encoding="utf-8") == "keep"


def test_capacity_eviction_keeps_stronger_mapping_evidence(tmp_path):
    store = TimingCandidateStore(tmp_path, {"audio_sha256":"audio"})
    store.save({"scope":"job", "provider":"strong", "timings":[],
                "mapping_rank":[True, 9700, -24, 0]})
    for index in range(40):
        store.save({"scope":"job", "provider":f"weak-{index}", "timings":[],
                    "mapping_rank":[True, 4100, -690, 0]})
    assert "strong" in {item["provider"] for item in store.candidates()}
    assert len(list(store.candidates())) == 32


def test_save_recovers_payload_published_before_index_crash(tmp_path, monkeypatch):
    store = TimingCandidateStore(tmp_path, {"audio_sha256": "audio"})
    store.save({"scope": "job", "provider": "first", "timings": []})
    original = timing_store.write_atomic_json

    def crash_index(path, payload):
        if path == store.index_path:
            raise OSError("simulated index publication failure")
        return original(path, payload)

    monkeypatch.setattr(timing_store, "write_atomic_json", crash_index)
    with pytest.raises(OSError, match="simulated"):
        store.save({"scope": "job", "provider": "orphan", "timings": []})
    monkeypatch.setattr(timing_store, "write_atomic_json", original)
    part = tmp_path / ("a" * 64 + "." + "b" * 32 + ".part")
    part.write_text("incomplete", encoding="utf-8")
    unrelated = tmp_path / "user-note.part"
    unrelated.write_text("keep", encoding="utf-8")
    store.save({"scope": "job", "provider": "next", "timings": []})
    assert {item["provider"] for item in store.candidates()} == {"first", "orphan", "next"}
    assert not part.exists()
    assert unrelated.read_text(encoding="utf-8") == "keep"


def test_blocked_eviction_stops_growth_and_is_retried_on_next_save(tmp_path, monkeypatch):
    store = TimingCandidateStore(tmp_path, {"audio_sha256": "audio"})
    for index in range(32):
        store.save({"scope": "job", "provider": f"old-{index}", "timings": []})
    original = Path.unlink

    def blocked(path, *args, **kwargs):
        if path.suffix == ".json" and len(path.stem) == 64:
            raise PermissionError("isolated file lock")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", blocked)
    with pytest.raises(OSError, match="capacity"):
        store.save({"scope": "job", "provider": "new", "timings": []})
    assert len([path for path in tmp_path.glob("*.json") if len(path.stem) == 64]) == 32
    monkeypatch.setattr(Path, "unlink", original)
    store.save({"scope": "job", "provider": "new", "timings": []})
    assert len(list(store.candidates())) == 32
    assert next(store.candidates())["provider"] == "new"
    assert len([path for path in tmp_path.glob("*.json") if len(path.stem) == 64]) == 32
