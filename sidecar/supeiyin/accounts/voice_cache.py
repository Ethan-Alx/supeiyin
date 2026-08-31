from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path

from supeiyin.domain.models import AzureAccount, AzureVoice
from supeiyin.media.atomic import atomic_replace


class VoiceCatalogCache:
    """Persistent, non-secret voice catalog cache scoped to account identity."""

    schema_version = 1

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    def get(self, account: AzureAccount) -> list[AzureVoice]:
        with self._lock:
            accounts = self._read().get("accounts")
            entry = accounts.get(account.id) if isinstance(accounts, dict) else None
        if not isinstance(entry, dict):
            return []
        if entry.get("region") != account.region:
            return []
        if int(entry.get("credential_version") or 0) != account.credential_version:
            return []
        raw_voices = entry.get("voices")
        if not isinstance(raw_voices, list):
            return []
        voices: list[AzureVoice] = []
        for item in raw_voices:
            if not isinstance(item, dict):
                continue
            short_name = str(item.get("short_name") or "")
            locale = str(item.get("locale") or "")
            if not short_name or not locale:
                continue
            voices.append(
                AzureVoice(
                    short_name=short_name,
                    locale=locale,
                    gender=str(item.get("gender") or "Unknown"),
                    local_name=str(item.get("local_name") or short_name),
                    voice_type=str(item.get("voice_type") or "Unknown"),
                    sample_rate_hertz=int(item.get("sample_rate_hertz") or 0),
                    styles=tuple(str(value) for value in item.get("styles") or []),
                )
            )
        return voices

    def put(self, account: AzureAccount, voices: list[AzureVoice]) -> None:
        with self._lock:
            payload = self._read()
            accounts = payload.setdefault("accounts", {})
            if not isinstance(accounts, dict):
                accounts = {}
                payload["accounts"] = accounts
            accounts[account.id] = {
                "region": account.region,
                "credential_version": account.credential_version,
                "updated_at": datetime.now(UTC).isoformat(),
                "voices": [
                    {
                        "short_name": voice.short_name,
                        "locale": voice.locale,
                        "gender": voice.gender,
                        "local_name": voice.local_name,
                        "voice_type": voice.voice_type,
                        "sample_rate_hertz": voice.sample_rate_hertz,
                        "styles": list(voice.styles),
                    }
                    for voice in voices
                ],
            }
            self._write(payload)

    def delete(self, account_id: str) -> None:
        with self._lock:
            payload = self._read()
            accounts = payload.get("accounts")
            if not isinstance(accounts, dict) or account_id not in accounts:
                return
            accounts.pop(account_id, None)
            self._write(payload)

    def _read(self) -> dict[str, object]:
        if not self.path.is_file():
            return {"schema_version": self.schema_version, "accounts": {}}
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"schema_version": self.schema_version, "accounts": {}}
        if not isinstance(payload, dict) or payload.get("schema_version") != self.schema_version:
            return {"schema_version": self.schema_version, "accounts": {}}
        return payload

    def _write(self, payload: dict[str, object]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part_path = self.path.with_suffix(f"{self.path.suffix}.part")
        part_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        atomic_replace(part_path, self.path)
