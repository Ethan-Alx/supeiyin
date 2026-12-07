from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from supeiyin.media.atomic import atomic_replace

DEFAULT_TTL_SECONDS_BY_STATE = {
    "supported": 7 * 24 * 60 * 60,
    "live_supported": 7 * 24 * 60 * 60,
    "static_supported": 24 * 60 * 60,
    "unsupported": 24 * 60 * 60,
    "auth_failed": 60 * 60,
    "transient_failed": 30 * 60,
    "expired_job": 30 * 60,
}


@dataclass(frozen=True, slots=True)
class BatchCapabilityEntry:
    state: str
    reason: str
    updated_at: str
    checked_at: str = ""
    expires_at: str = ""
    source: str = ""
    last_error_code: str = ""
    request_id: str = ""


class BatchCapabilityCache:
    def __init__(
        self,
        path: Path,
        *,
        ttl_seconds_by_state: dict[str, int] | None = None,
    ) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self.ttl_seconds_by_state = {
            **DEFAULT_TTL_SECONDS_BY_STATE,
            **(ttl_seconds_by_state or {}),
        }

    @staticmethod
    def _key(
        region: str,
        voice_name: str,
        output_format: str,
        *,
        account_scope: str | None = None,
    ) -> str:
        parts = [
            region.strip().lower(),
            voice_name.strip(),
            output_format.strip().lower(),
        ]
        if account_scope:
            parts.insert(0, account_scope.strip())
        return "|".join(parts)

    @staticmethod
    def _legacy_key(region: str, voice_name: str, output_format: str) -> str:
        return "|".join(
            [
                region.strip().lower(),
                voice_name.strip(),
                output_format.strip().lower(),
            ]
        )

    def lookup(
        self,
        region: str,
        voice_name: str,
        output_format: str,
        *,
        account_scope: str | None = None,
    ) -> BatchCapabilityEntry | None:
        with self._lock:
            data = self._read()
            key = self._key(
                region,
                voice_name,
                output_format,
                account_scope=account_scope,
            )
            raw = data.get(key)
            legacy_key = None
            if raw is None:
                legacy_key = self._legacy_key(region, voice_name, output_format)
                raw = data.get(legacy_key)
            if not isinstance(raw, dict):
                return None
            state = str(raw.get("state") or "")
            if not state:
                return None
            updated_at = str(raw.get("updated_at") or "")
            if self._is_expired(state, updated_at):
                data.pop(key, None)
                if legacy_key is not None:
                    data.pop(legacy_key, None)
                self._write(data)
                return None
            return BatchCapabilityEntry(
                state=state,
                reason=str(raw.get("reason") or ""),
                updated_at=updated_at,
                checked_at=str(raw.get("checked_at") or updated_at),
                expires_at=str(raw.get("expires_at") or ""),
                source=str(raw.get("source") or ""),
                last_error_code=str(raw.get("last_error_code") or ""),
                request_id=str(raw.get("request_id") or ""),
            )

    def _is_expired(self, state: str, updated_at: str) -> bool:
        raw_date = updated_at
        ttl_seconds = self.ttl_seconds_by_state.get(state)
        if ttl_seconds is None or ttl_seconds <= 0:
            return False
        try:
            updated = datetime.fromisoformat(raw_date)
        except ValueError:
            return True
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=UTC)
        age_seconds = (datetime.now(UTC) - updated).total_seconds()
        return age_seconds > ttl_seconds

    def _entry_payload(
        self,
        *,
        state: str,
        reason: str,
        source: str,
        last_error_code: str = "",
        request_id: str = "",
    ) -> dict[str, str]:
        checked = datetime.now(UTC)
        ttl_seconds = self.ttl_seconds_by_state.get(state)
        expires = (
            datetime.fromtimestamp(checked.timestamp() + ttl_seconds, tz=UTC).isoformat()
            if ttl_seconds and ttl_seconds > 0
            else ""
        )
        return {
            "state": state,
            "reason": str(reason)[:500],
            "updated_at": checked.isoformat(),
            "checked_at": checked.isoformat(),
            "expires_at": expires,
            "source": source,
            "last_error_code": last_error_code,
            "request_id": request_id,
        }

    def mark_unsupported(
        self,
        region: str,
        voice_name: str,
        output_format: str,
        reason: str,
        *,
        account_scope: str | None = None,
    ) -> None:
        self._mark(
            region,
            voice_name,
            output_format,
            state="unsupported",
            reason=reason or "Azure reported this Batch combination is unsupported",
            source="job_failure",
            last_error_code="BATCH_UNSUPPORTED",
            request_id="",
            account_scope=account_scope,
        )

    def mark_supported(
        self,
        region: str,
        voice_name: str,
        output_format: str,
        reason: str,
        *,
        account_scope: str | None = None,
    ) -> None:
        self._mark(
            region,
            voice_name,
            output_format,
            state="live_supported",
            reason=reason or "Batch succeeded for this region and voice",
            source="job_success",
            last_error_code="",
            request_id="",
            account_scope=account_scope,
        )

    def mark_auth_failed(
        self,
        region: str,
        voice_name: str,
        output_format: str,
        reason: str,
        *,
        account_scope: str | None = None,
    ) -> None:
        self._mark(
            region,
            voice_name,
            output_format,
            state="auth_failed",
            reason=reason or "Azure Batch endpoint rejected this key/region; REST may still work",
            source="job_failure",
            last_error_code="BATCH_AUTH_FAILED",
            request_id="",
            account_scope=account_scope,
        )

    def mark_transient_failed(
        self,
        region: str,
        voice_name: str,
        output_format: str,
        reason: str,
        *,
        account_scope: str | None = None,
        request_id: str = "",
    ) -> None:
        self._mark(
            region,
            voice_name,
            output_format,
            state="transient_failed",
            reason=reason or "Azure Batch endpoint is temporarily unavailable",
            source="job_failure",
            last_error_code="BATCH_TRANSIENT",
            request_id=request_id,
            account_scope=account_scope,
        )

    def mark_expired_job(
        self,
        region: str,
        voice_name: str,
        output_format: str,
        reason: str,
        *,
        account_scope: str | None = None,
        request_id: str = "",
    ) -> None:
        self._mark(
            region,
            voice_name,
            output_format,
            state="expired_job",
            reason=reason or "The remote Batch synthesis record has expired",
            source="job_poll",
            last_error_code="BATCH_JOB_EXPIRED",
            request_id=request_id,
            account_scope=account_scope,
        )

    def _mark(
        self,
        region: str,
        voice_name: str,
        output_format: str,
        *,
        state: str,
        reason: str,
        source: str,
        last_error_code: str,
        request_id: str,
        account_scope: str | None,
    ) -> None:
        with self._lock:
            data = self._read()
            data[
                self._key(
                    region,
                    voice_name,
                    output_format,
                    account_scope=account_scope,
                )
            ] = self._entry_payload(
                state=state,
                reason=reason,
                source=source,
                last_error_code=last_error_code,
                request_id=request_id,
            )
            self._write(data)

    def clear(self) -> None:
        with self._lock:
            self._write({})

    def clear_account(self, account_scope: str) -> None:
        scope = account_scope.strip()
        if not scope:
            return
        prefix = f"{scope}|"
        with self._lock:
            data = {
                key: value
                for key, value in self._read().items()
                if not key.startswith(prefix)
            }
            self._write(data)

    def summary(self) -> dict[str, object]:
        with self._lock:
            data = self._read()
        states: dict[str, int] = {}
        entries: list[dict[str, str]] = []
        for key, value in data.items():
            if not isinstance(value, dict):
                continue
            state = str(value.get("state") or "unknown")
            states[state] = states.get(state, 0) + 1
            entries.append(
                {
                    "key": key,
                    "state": state,
                    "reason": str(value.get("reason") or ""),
                    "updated_at": str(value.get("updated_at") or ""),
                    "checked_at": str(value.get("checked_at") or value.get("updated_at") or ""),
                    "expires_at": str(value.get("expires_at") or ""),
                    "source": str(value.get("source") or ""),
                    "last_error_code": str(value.get("last_error_code") or ""),
                    "request_id": str(value.get("request_id") or ""),
                }
            )
        entries.sort(key=lambda item: item["updated_at"], reverse=True)
        return {
            "path": str(self.path),
            "entry_count": len(entries),
            "states": states,
            "recent_entries": entries[:10],
        }

    def _read(self) -> dict[str, dict[str, str]]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, data: dict[str, dict[str, str]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part_path = self.path.with_suffix(f"{self.path.suffix}.{uuid4().hex}.part")
        try:
            with part_path.open("w", encoding="utf-8", newline="\n") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            atomic_replace(part_path, self.path)
        except BaseException:
            part_path.unlink(missing_ok=True)
            raise
