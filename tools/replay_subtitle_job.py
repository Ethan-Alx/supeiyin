from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from supeiyin.alignment.runner import LocalAlignmentRunner
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline
from supeiyin.subtitles.service import SubtitleService


def _read_json(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"JSON root must be an object: {path}")
    return data


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def inspect_fixture(fixture_root: Path) -> dict[str, object]:
    """Inspect a v2.9 offline replay fixture without calling Azure."""
    source_path = fixture_root / "source.txt"
    manifest_path = fixture_root / "manifest.json"
    invariants_path = fixture_root / "expected_invariants.json"
    if not source_path.is_file():
        raise FileNotFoundError(f"fixture is missing source.txt: {source_path}")
    if not manifest_path.is_file():
        raise FileNotFoundError(f"fixture is missing manifest.json: {manifest_path}")
    source_text = source_path.read_text(encoding="utf-8-sig")
    manifest = _read_json(manifest_path)
    invariants = _read_json(invariants_path) if invariants_path.is_file() else {}
    case_id = str(manifest.get("case_id") or fixture_root.name)
    language = str(manifest.get("language") or "")
    if not language:
        raise ValueError("fixture manifest must include language")
    expected_hash = manifest.get("source_sha256")
    actual_hash = _sha256_text(source_text)
    if expected_hash is not None and str(expected_hash) != actual_hash:
        raise ValueError(
            f"source_sha256 mismatch for {case_id}: {expected_hash} != {actual_hash}"
        )
    timing_dir = fixture_root / "timing_candidates"
    timing_candidates = sorted(
        path.name for path in timing_dir.glob("*.json")
    ) if timing_dir.is_dir() else []
    return {
        "fixture_root": str(fixture_root.resolve()),
        "case_id": case_id,
        "language": language,
        "source_characters": len(source_text),
        "source_sha256": actual_hash,
        "timing_candidate_count": len(timing_candidates),
        "timing_candidates": timing_candidates,
        "expected_invariants": invariants,
    }


def replay_fixture(
    fixture_root: Path,
    *,
    output_path: Path,
) -> dict[str, object]:
    """Run a captured timing candidate through mapping, layout and SRT readback."""

    fixture_root = Path(fixture_root).resolve()
    summary = inspect_fixture(fixture_root)
    source_text = (fixture_root / "source.txt").read_text(encoding="utf-8-sig")
    candidates = sorted((fixture_root / "timing_candidates").glob("*.json"))
    if not candidates:
        raise ValueError(f"fixture has no timing candidate: {fixture_root}")
    payload = _read_json(candidates[0])
    raw_timings = payload.get("timings")
    if not isinstance(raw_timings, list) or not raw_timings:
        raise ValueError(
            f"fixture timing candidate has no replayable timings: {candidates[0]}"
        )
    timings: list[RawTiming] = []
    for index, raw in enumerate(raw_timings, start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"fixture timing #{index} must be an object")
        try:
            timing = RawTiming(
                text=str(raw["text"]),
                start_ms=int(raw["start_ms"]),
                end_ms=int(raw["end_ms"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"fixture timing #{index} is invalid") from exc
        if not timing.text or timing.start_ms < 0 or timing.end_ms <= timing.start_ms:
            raise ValueError(f"fixture timing #{index} is invalid")
        timings.append(timing)
    audio_duration_ms = int(payload.get("audio_duration_ms") or timings[-1].end_ms)
    pipeline = SubtitlePipeline()
    document = pipeline.build(
        source_text=source_text,
        language=str(summary["language"]),
        timings=timings,
        audio_duration_ms=audio_duration_ms,
    )
    output_path = pipeline.write_srt(document, output_path)
    invariants = summary["expected_invariants"]
    assert isinstance(invariants, dict)
    boundaries = {cue.source_end for cue in document.cues[:-1]}
    forbidden_split_count = 0
    for phrase in invariants.get("forbidden_splits", []):
        phrase = str(phrase)
        start = source_text.find(phrase)
        if start < 0:
            raise ValueError(f"fixture forbidden split phrase is absent: {phrase}")
        end = start + len(phrase)
        forbidden_split_count += sum(start < boundary < end for boundary in boundaries)
    forbidden_standalone = {str(item) for item in invariants.get("forbidden_standalone", [])}
    forbidden_standalone_count = sum(
        cue.text.strip() in forbidden_standalone for cue in document.cues
    )
    quality = document.quality.as_dict()
    return {
        "case_id": summary["case_id"],
        "language": summary["language"],
        "pipeline_version": pipeline.version,
        "timing_candidate": str(candidates[0]),
        "timing_count": len(timings),
        "srt_path": str(output_path),
        "srt_readback_verified": output_path.is_file() and bool(output_path.read_text(encoding="utf-8").strip()),
        "forbidden_split_count": forbidden_split_count,
        "forbidden_standalone_count": forbidden_standalone_count,
        **quality,
    }


def inspect_fixtures(fixtures_root: Path) -> dict[str, object]:
    """Inspect all direct child fixtures under a golden fixture root."""
    if not fixtures_root.is_dir():
        raise FileNotFoundError(f"fixtures root is missing: {fixtures_root}")
    cases = [
        inspect_fixture(path)
        for path in sorted(fixtures_root.iterdir())
        if path.is_dir()
    ]
    languages = sorted({str(case["language"]) for case in cases})
    return {
        "fixture_root": str(fixtures_root),
        "case_count": len(cases),
        "languages": languages,
        "cases": cases,
    }


async def replay(
    *,
    database: Path,
    job_id: str,
    output_path: Path,
    internal_root: Path,
) -> dict[str, object]:
    repository = Repository(database)
    job = repository.get_job(job_id)
    chunks = repository.list_chunks(job_id)
    if job.merged_path is None or not job.merged_path.is_file():
        raise FileNotFoundError(f"missing merged audio for {job_id}")
    service = SubtitleService(
        alignment_runner=LocalAlignmentRunner(),
        internal_root=internal_root,
    )
    result = await service.generate(
        job=job,
        chunks=chunks,
        merged_path=job.merged_path,
        srt_path=output_path,
        azure_word_paths={},
    )
    return {
        "job_id": job.id,
        "pipeline_version": service.pipeline.version,
        "timing_source": result.source,
        "srt_path": str(result.srt_path),
        "quality": result.quality,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay subtitle generation without Azure")
    parser.add_argument("--fixture-root", type=Path)
    parser.add_argument("--fixtures-root", type=Path)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--job-id")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--internal-root", type=Path)
    args = parser.parse_args()
    if args.fixtures_root is not None:
        print(json.dumps(inspect_fixtures(args.fixtures_root), ensure_ascii=False, indent=2))
        return 0
    if args.fixture_root is not None:
        result = (
            replay_fixture(args.fixture_root, output_path=args.output)
            if args.output is not None
            else inspect_fixture(args.fixture_root)
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    missing = [
        name
        for name in ("database", "job_id", "output", "internal_root")
        if getattr(args, name) is None
    ]
    if missing:
        parser.error(
            "--database, --job-id, --output and --internal-root are required "
            "unless --fixture-root is used"
        )
    result = asyncio.run(
        replay(
            database=args.database,
            job_id=args.job_id,
            output_path=args.output,
            internal_root=args.internal_root,
        )
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
