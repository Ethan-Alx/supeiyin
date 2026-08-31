from __future__ import annotations

import json
import sys
from pathlib import Path

import requests


def main() -> int:
    path = Path(sys.argv[1])
    voice_names = sys.argv[2:]
    data = json.loads(path.read_text(encoding="utf-8"))
    key = str(data.get("api_key") or "").strip()
    region = str(data.get("region") or "").strip() or "eastus"
    if not key:
        print(json.dumps({"ok": False, "region": region, "error": "missing_key"}))
        return 2
    response = requests.get(
        f"https://{region}.tts.speech.microsoft.com/cognitiveservices/voices/list",
        headers={"Ocp-Apim-Subscription-Key": key},
        timeout=20,
    )
    result = {
        "ok": response.ok,
        "region": region,
        "status": response.status_code,
        "voice_count": 0,
        "voices": {},
    }
    if response.ok:
        voices = response.json()
        names = {voice.get("ShortName") for voice in voices}
        result["voice_count"] = len(voices)
        result["voices"] = {name: name in names for name in voice_names}
    else:
        result["error"] = response.text[:160]
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if response.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
