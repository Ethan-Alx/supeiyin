"""Read known Azure Batch result bundles as local, untrusted timing evidence."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
import unicodedata
import uuid
import xml.etree.ElementTree as ET
import zipfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from supeiyin.media.atomic import atomic_replace
from supeiyin.media.audio import validate_audio
from supeiyin.persistence.executor import DatabaseExecutor
from supeiyin.subtitles.canonical import canonicalize_timing_text
from supeiyin.subtitles.pipeline import RawTiming, SourceAtom, TimingMappingError, map_timings
from supeiyin.subtitles.timing_store import file_sha256, write_atomic_json
from supeiyin.subtitles.word_boundaries import group_instant_words
from supeiyin.text.ingest import read_document

_IO = DatabaseExecutor(max_workers=2, max_queue=8)
_MAX_FILES = 2048
_MAX_JSON = 16 * 1024 * 1024
_MAX_MEMBER = 1024 * 1024 * 1024
_MAX_TOTAL = 4 * _MAX_MEMBER


def _safe_name(value: object) -> str:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        raise ValueError("结果包成员路径无效")
    if value.startswith("/") or any(part in {"", ".", ".."} for part in value.split("/")):
        raise ValueError("结果包成员路径越界")
    return value


def _reject_link(path: Path) -> None:
    metadata = path.lstat()
    if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & 0x400:
        raise ValueError("结果包不支持链接或重解析点")


class TimingBundle:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        _reject_link(self.path)
        self.root = self.path.resolve()
        self.archive = None
        self.members: dict[str, zipfile.ZipInfo] = {}
        self.prefix = ""
        if self.path.is_dir():
            self._validate_directory()
            return
        if self.path.suffix.lower() != ".zip" or self.path.stat().st_size > _MAX_TOTAL:
            raise ValueError("请选择 Azure Batch 结果目录或 ZIP，压缩包大小上限为4GiB")
        archive = zipfile.ZipFile(self.path)
        try:
            infos = archive.infolist()
            if len(infos) > _MAX_FILES:
                raise ValueError("结果包文件数量超过2048")
            names = set()
            total = 0
            for info in infos:
                name = _safe_name(info.filename.rstrip("/"))
                key = name.casefold()
                if key in names:
                    raise ValueError("结果包含重复成员名")
                names.add(key)
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode) or info.flag_bits & 1:
                    raise ValueError("结果包不支持链接或加密成员")
                if info.is_dir():
                    continue
                total += info.file_size
                if (
                    info.file_size > _MAX_MEMBER
                    or total > _MAX_TOTAL
                    or info.file_size > max(1024 * 1024, info.compress_size * 200)
                ):
                    raise ValueError("结果包解压体积或压缩比超限")
                self.members[name] = info
            summaries = [
                name for name in self.members if PurePosixPath(name).name == "summary.json"
            ]
            if len(summaries) != 1:
                raise ValueError("结果包必须包含唯一的 summary.json")
            self.prefix = summaries[0][: -len("summary.json")]
        except BaseException:
            archive.close()
            raise
        self.archive = archive

    def _validate_directory(self) -> None:
        pending = [self.root]
        count = total = 0
        names: set[str] = set()
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    count += 1
                    if count > _MAX_FILES:
                        raise ValueError("结果包文件数量超过2048")
                    path = Path(entry.path)
                    _reject_link(path)
                    name = _safe_name(path.relative_to(self.root).as_posix())
                    if name.casefold() in names:
                        raise ValueError("结果包含重复成员名")
                    names.add(name.casefold())
                    metadata = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(metadata.st_mode):
                        pending.append(path)
                    elif stat.S_ISREG(metadata.st_mode):
                        total += metadata.st_size
                        if metadata.st_size > _MAX_MEMBER or total > _MAX_TOTAL:
                            raise ValueError("结果包成员或总大小超限")
                    else:
                        raise ValueError("结果包只支持普通文件和目录")

    def close(self):
        if self.archive is not None:
            self.archive.close()

    def local_path(self, name: str) -> Path:
        name = _safe_name(name)
        path = self.root
        for part in name.split("/"):
            path = path / part
            _reject_link(path)
        if not path.resolve().is_relative_to(self.root) or not path.is_file():
            raise ValueError("结果包成员不在指定目录内")
        if path.stat().st_size > _MAX_MEMBER:
            raise ValueError("结果包成员超过1GiB")
        return path

    @contextmanager
    def open(self, name: str):
        name = _safe_name(name)
        if self.archive is None:
            with self.local_path(name).open("rb") as stream:
                yield stream
        else:
            info = self.members.get(self.prefix + name)
            if info is None:
                raise ValueError(f"结果包缺少文件：{name}")
            with self.archive.open(info) as stream:
                yield stream

    def read_json(self, name: str):
        with self.open(name) as stream:
            data = stream.read(_MAX_JSON + 1)
        if len(data) > _MAX_JSON:
            raise ValueError("结果包JSON超过16MiB")
        return json.loads(data.decode("utf-8-sig")), hashlib.sha256(data).hexdigest()

    def audio_identity(self, name: str):
        if Path(name).suffix.lower() not in {".mp3", ".wav"}:
            raise ValueError("结果包音频仅支持MP3和WAV")
        if self.archive is None:
            path = self.local_path(name)
            before = path.stat()
            info, digest = validate_audio(path), file_sha256(path)
            after = path.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError("音频在预检期间发生变化")
            return info, digest
        # Only the selected audio is materialized in an isolated temporary
        # directory. No archive member controls its extraction destination.
        with tempfile.TemporaryDirectory(prefix="supeiyin-bundle-preview-") as temporary:
            path = Path(temporary) / ("audio" + Path(name).suffix.lower())
            with self.open(name) as source, path.open("wb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)
            return validate_audio(path), file_sha256(path)


def _summary_source(row: dict) -> tuple[str | None, str]:
    contents = row.get("contents")
    if not isinstance(contents, list) or len(contents) != 1 or not isinstance(contents[0], str):
        return None, "source_required"
    text = contents[0]
    if not text.lstrip().startswith("<"):
        return text, "summary_text"
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        return None, "source_required"
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None, "source_required"
    # Styling wrappers preserve the enclosed manuscript. Text replacement and
    # embedded audio elements still require an explicit original manuscript.
    synthesis = "http://www.w3.org/2001/10/synthesis"
    mstts = "https://www.w3.org/2001/mstts"
    allowed = {f"{{{synthesis}}}{name}" for name in ("speak", "voice", "prosody")}
    allowed.update({"speak", "voice", "prosody", f"{{{mstts}}}express-as"})
    if root.tag not in {"speak", f"{{{synthesis}}}speak"} or any(
        element.tag not in allowed for element in root.iter()
    ):
        return None, "source_required"
    return "".join(root.itertext()).strip(), "summary_ssml"


def _boundaries(
    data: object, *, duration_ms: int, tolerance_ms: int, anomalies: list[dict] | None = None
) -> tuple[list[RawTiming], int]:
    if not isinstance(data, list) or len(data) > 150_000:
        raise ValueError("时间边界必须是最多150000项的已知Batch数组")
    result = []
    zero_punctuation = 0
    previous = 0
    for entry in data:
        if not isinstance(entry, dict) or not isinstance(entry.get("Text"), str):
            raise ValueError("时间边界缺少Text")
        start, duration = entry.get("AudioOffset"), entry.get("Duration")
        instant_punctuation = duration == 0 and not any(
            unicodedata.category(char)[0] in {"L", "N"} for char in entry["Text"]
        )
        if (
            type(start) is not int
            or type(duration) is not int
            or start < 0
            or (not instant_punctuation and start < previous)
            or duration < 0
            or start + duration > duration_ms + tolerance_ms
        ):
            raise ValueError("时间边界无效；AudioOffset和Duration必须使用毫秒且落在音频内")
        if not instant_punctuation:
            previous = start
        if duration == 0:
            if any(unicodedata.category(char)[0] in {"L", "N"} for char in entry["Text"]):
                result.append(RawTiming(entry["Text"], start, start))
            else:
                zero_punctuation += 1
            continue
        if entry["Text"].strip():
            result.append(RawTiming(entry["Text"], start, start + duration))
    return group_instant_words(result, anomalies=anomalies), zero_punctuation


def preview_bundle(
    bundle_path: Path,
    *,
    input_path: Path | None = None,
    input_text: str | None = None,
    _entry_id: str | None = None,
    _include_payload: bool = False,
) -> dict[str, object]:
    bundle = TimingBundle(bundle_path)
    try:
        summary, summary_hash = bundle.read_json("summary.json")
        rows = summary.get("results") if isinstance(summary, dict) else None
        if not isinstance(rows, list) or not rows or len(rows) > _MAX_FILES:
            raise ValueError("summary.json缺少有效results数组")
        provided = (
            input_text
            if input_text is not None
            else (read_document(input_path) if input_path else None)
        )
        entries = []
        for index, row in enumerate(rows):
            if _entry_id is not None and str(index) != _entry_id:
                continue
            if not isinstance(row, dict):
                raise ValueError("summary结果项必须是对象")
            if row.get("status") not in (None, "Succeeded"):
                # Partial Batch results legitimately omit all artifact names
                # for failed inputs. Keep their original index for selection
                # while allowing successful siblings to be imported.
                entries.append({
                    "entry_id": str(index),
                    "audio_name": f"第{index + 1}项（未成功）",
                    "audio_sha256": None,
                    "source_origin": "source_required",
                    "source_preview": "",
                    "source_characters": 0,
                    "source_sha256": None,
                    "duration_ms": 0,
                    "word_count": 0,
                    "usable_word_count": 0,
                    "sentence_count": 0,
                    "zero_duration_punctuation": 0,
                    "timing_level": "none",
                    "can_relayout": False,
                    "issues": ["此项未成功合成，请选择结果包中已成功的配音项"],
                    "fingerprint": hashlib.sha256(
                        f"{summary_hash}:{index}".encode()
                    ).hexdigest(),
                    "pairing_provenance": "user_provided_bundle",
                    "acoustic_match_verified": False,
                })
                continue
            audio_name = _safe_name(row.get("audioFileName"))
            info, audio_hash = bundle.audio_identity(audio_name)
            duration_ms = round(info.duration_seconds * 1000)
            source, origin = (
                (provided, "user_source") if provided is not None else _summary_source(row)
            )
            # Match SourceDocument's UTF-8 text snapshot normalization. Otherwise
            # Windows pasted text changes identity on its first disk read.
            if source is not None:
                source = source.replace("\r\n", "\n").replace("\r", "\n")
                if len(source) > 2_000_000:
                    raise ValueError("结果包原稿超过200万字符")
            source_hash = (
                hashlib.sha256(source.encode("utf-8")).hexdigest() if source is not None else None
            )
            hashes = {}
            timings = {}
            counts = {}
            zero_count = 0
            boundary_warnings = []
            zero_word_runs = []
            for level, field in (
                ("word", "wordBoundaryFileName"),
                ("sentence", "sentenceBoundaryFileName"),
            ):
                name = row.get(field)
                if not name:
                    timings[level] = []
                    counts[level] = 0
                    continue
                data, hashes[level] = bundle.read_json(_safe_name(name))
                try:
                    timings[level], zeros = _boundaries(
                        data,
                        duration_ms=duration_ms,
                        tolerance_ms=48 if audio_name.lower().endswith(".mp3") else 1,
                        anomalies=zero_word_runs if level == "word" else None,
                    )
                except ValueError:
                    if level != "sentence" or not timings.get("word"):
                        raise
                    # Sentence timing is optional preview context. It cannot
                    # invalidate independently validated word timing, nor may
                    # an invalid sentence be clamped into timing evidence.
                    timings[level], counts[level] = [], 0
                    boundary_warnings.append("句级时间未通过校验，已忽略；继续使用词级时间生成字幕")
                    continue
                counts[level] = len(data)
                zero_count += zeros
            issues = []
            source_canonical = canonicalize_timing_text(source or "")
            if not source or not source.strip():
                issues.append("请提供原文；当前summary不能可靠还原原稿")
            elif not source_canonical:
                issues.append("原文缺少可匹配的文字，请提供完整配音原稿")
            if not timings["word"]:
                issues.append("缺少词级时间；句级时间仅用于粗范围预览")
            elif (
                source_canonical
                and source_canonical != canonicalize_timing_text(
                    "".join(timing.text for timing in timings["word"])
                )
            ):
                try:
                    # Preview checks ordered text pairing with the existing
                    # mapper, without language-specific layout or invented
                    # word times. Publication still validates actual atoms.
                    map_timings(
                        [SourceAtom(source, 0, len(source))],
                        timings["word"],
                        audio_duration_ms=duration_ms,
                        minimum_confidence=0.95,
                    )
                except TimingMappingError:
                    issues.append("词级时间与原文无法可靠对应，请核对所选结果项和原稿")
            identity = {
                "summary": summary_hash,
                "audio": audio_hash,
                "source": source_hash,
                "boundaries": hashes,
                "entry_id": str(index),
                "source_origin": origin,
            }
            fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
            entries.append(
                {
                    "entry_id": str(index),
                    "audio_name": audio_name,
                    "audio_sha256": audio_hash,
                    "source_origin": origin,
                    "source_preview": (source or "")[:240],
                    "source_characters": len(source or ""),
                    "source_sha256": source_hash,
                    "duration_ms": duration_ms,
                    "word_count": counts["word"],
                    "usable_word_count": len(timings["word"]),
                    "sentence_count": counts["sentence"],
                    "zero_duration_punctuation": zero_count,
                    "zero_duration_word_runs": zero_word_runs,
                    "timing_level": "word"
                    if timings["word"]
                    else "sentence"
                    if timings["sentence"]
                    else "none",
                    "can_relayout": not issues,
                    "issues": issues + boundary_warnings,
                    "fingerprint": fingerprint,
                    "pairing_provenance": "user_provided_bundle",
                    "acoustic_match_verified": False,
                }
            )
            if _include_payload:
                entries[-1].update(
                    {
                        "_source_text": source,
                        "_local_audio_path": str(bundle.local_path(audio_name))
                        if bundle.archive is None
                        else None,
                        "_timings": [
                            {"text": item.text, "start_ms": item.start_ms, "end_ms": item.end_ms}
                            for item in timings["word"]
                        ],
                        "_sentence_timings": [
                            {"text": item.text, "start_ms": item.start_ms, "end_ms": item.end_ms}
                            for item in timings["sentence"]
                        ],
                    }
                )
        return {"schema_version": 1, "entries": entries}
    finally:
        bundle.close()


async def preview_bundle_async(bundle_path: Path, **options):
    return await _IO.run(preview_bundle, bundle_path, **options)


def load_bundle_entry(
    bundle_path: Path,
    entry_id: str,
    *,
    expected_fingerprint: str | None = None,
    input_path: Path | None = None,
    input_text: str | None = None,
):
    result = preview_bundle(
        bundle_path,
        input_path=input_path,
        input_text=input_text,
        _entry_id=entry_id,
        _include_payload=True,
    )
    if not result["entries"]:
        raise ValueError("所选结果项不存在，请重新预检")
    entry = result["entries"][0]
    if expected_fingerprint is not None and entry["fingerprint"] != expected_fingerprint:
        raise ValueError("结果包或原稿已变化，请重新预检")
    if not entry["can_relayout"]:
        raise ValueError("；".join(entry["issues"]))
    return entry


async def load_bundle_entry_async(bundle_path: Path, entry_id: str, **options):
    return await _IO.run(load_bundle_entry, bundle_path, entry_id, **options)


def materialize_bundle_entry(
    *,
    bundle_path: Path,
    entry_id: str,
    fingerprint: str,
    audio_path: Path,
    manifest_path: Path,
    input_text: str | None = None,
):
    entry = load_bundle_entry(
        bundle_path, entry_id, expected_fingerprint=fingerprint, input_text=input_text
    )
    if entry["_local_audio_path"] is None:
        audio_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = audio_path.with_suffix(f".{uuid.uuid4().hex}.part")
        bundle = TimingBundle(bundle_path)
        try:
            with bundle.open(entry["audio_name"]) as source, temporary.open("wb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)
                target.flush()
                os.fsync(target.fileno())
            if file_sha256(temporary) != entry["audio_sha256"]:
                raise ValueError("结果包音频在导入期间发生变化")
            atomic_replace(temporary, audio_path)
        finally:
            bundle.close()
            temporary.unlink(missing_ok=True)
    elif Path(entry["_local_audio_path"]).resolve() != audio_path.resolve():
        raise ValueError("结果包音频配对发生变化")
    body = {
        "schema": 1,
        "zero_duration_word_runs": entry.get("zero_duration_word_runs", []),
        "fingerprint": fingerprint,
        "audio_sha256": entry["audio_sha256"],
        "source_sha256": entry["source_sha256"],
        "source_origin": entry["source_origin"],
        "timings": entry["_timings"],
        "sentence_timings": entry["_sentence_timings"],
    }
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    write_atomic_json(manifest_path, {"content_sha256": digest, "body": body})
    return body


def load_materialized_timings(manifest_path: Path, fingerprint: str):
    if manifest_path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("已导入时间记录超过容量限制")
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("body"), dict):
        raise ValueError("已导入时间记录损坏")
    body = payload["body"]
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    if (
        body.get("schema") != 1
        or body.get("fingerprint") != fingerprint
        or payload.get("content_sha256") != digest
    ):
        raise ValueError("已导入时间记录身份不一致")
    return body
