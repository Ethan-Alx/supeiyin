from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from verify_release_artifacts import ROOT, sha256_file


def build_static_update_manifest(
    *,
    version: str,
    platform: str,
    update_url: str,
    signature: str,
    notes: str = "",
    pub_date: str | None = None,
    bundle_path: Path | None = None,
) -> dict[str, object]:
    if not update_url.startswith("https://"):
        raise ValueError("Tauri updater production URLs must use https://")
    if not signature.strip():
        raise ValueError("Tauri updater manifest requires the content of the .sig file")
    if not platform:
        raise ValueError("platform is required, for example windows-x86_64")

    platform_payload: dict[str, object] = {
        "signature": signature.strip(),
        "url": update_url,
    }
    if bundle_path is not None:
        if not bundle_path.exists():
            raise FileNotFoundError(bundle_path)
        platform_payload["size_bytes"] = bundle_path.stat().st_size
        platform_payload["sha256"] = sha256_file(bundle_path)

    return {
        "version": version,
        "notes": notes,
        "pub_date": pub_date or datetime.now(UTC).isoformat(),
        "platforms": {
            platform: platform_payload,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Write a static Tauri updater manifest after updater bundles are signed."
    )
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--version")
    parser.add_argument("--platform", default="windows-x86_64")
    parser.add_argument("--url", required=True, help="HTTPS URL of the signed updater bundle")
    parser.add_argument("--signature", help="Content of the updater .sig file")
    parser.add_argument("--signature-file", type=Path)
    parser.add_argument(
        "--bundle",
        type=Path,
        help="Optional local updater bundle for sha256/size metadata",
    )
    parser.add_argument("--notes", default="")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)

    root = args.root.resolve()
    version = args.version or json.loads((root / "version.json").read_text(encoding="utf-8-sig"))[
        "version"
    ]
    signature = args.signature
    if args.signature_file:
        signature = args.signature_file.read_text(encoding="utf-8").strip()
    if not signature:
        raise SystemExit("Provide --signature or --signature-file")

    manifest = build_static_update_manifest(
        version=str(version),
        platform=args.platform,
        update_url=args.url,
        signature=signature,
        notes=args.notes,
        bundle_path=args.bundle,
    )
    output = args.output or root / "docs" / f"latest-{version}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"TAURI_UPDATE_MANIFEST_WRITTEN {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
