from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SIDECAR_ROOT = ROOT / "sidecar"
if str(SIDECAR_ROOT) not in sys.path:
    sys.path.insert(0, str(SIDECAR_ROOT))

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey,
)
from local_subtitle_aligner.runtime import canonical_manifest_bytes  # noqa: E402


def sign_runtime_manifest(
    *,
    manifest_path: Path,
    private_key_path: Path,
    key_id: str,
    signature_path: Path,
    trusted_keys_path: Path | None = None,
    private_key_password: bytes | None = None,
) -> None:
    if not key_id.strip():
        raise ValueError("key_id cannot be empty")
    payload = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    private_key = serialization.load_pem_private_key(
        private_key_path.read_bytes(),
        password=private_key_password,
    )
    if not isinstance(private_key, Ed25519PrivateKey):
        raise TypeError("runtime manifest signing key must be Ed25519")
    signature = private_key.sign(canonical_manifest_bytes(payload))
    signature_path.parent.mkdir(parents=True, exist_ok=True)
    signature_path.write_text(
        json.dumps(
            {
                "algorithm": "ed25519",
                "key_id": key_id,
                "signature": base64.b64encode(signature).decode("ascii"),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    if trusted_keys_path is None:
        return
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    keys_payload: dict[str, object] = {"schema_version": 1, "keys": {}}
    if trusted_keys_path.is_file():
        existing = json.loads(trusted_keys_path.read_text(encoding="utf-8-sig"))
        if isinstance(existing, dict):
            keys_payload.update(existing)
    keys = keys_payload.get("keys")
    if not isinstance(keys, dict):
        keys = {}
        keys_payload["keys"] = keys
    keys[key_id] = base64.b64encode(public_key).decode("ascii")
    trusted_keys_path.parent.mkdir(parents=True, exist_ok=True)
    trusted_keys_path.write_text(
        json.dumps(keys_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sign the immutable subtitle runtime manifest with Ed25519."
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=(
            SIDECAR_ROOT
            / "local_subtitle_aligner"
            / "resources"
            / "runtime_pack_manifest.json"
        ),
    )
    parser.add_argument("--private-key", type=Path, required=True)
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--password-env")
    parser.add_argument("--signature", type=Path)
    parser.add_argument("--trusted-keys", type=Path)
    parser.add_argument(
        "--signature-only",
        action="store_true",
        help="sign without creating or modifying a trust-root file",
    )
    args = parser.parse_args(argv)
    password = None
    if args.password_env:
        import os

        raw_password = os.environ.get(args.password_env)
        if raw_password is None:
            raise SystemExit(f"environment variable is missing: {args.password_env}")
        password = raw_password.encode("utf-8")
    signature_path = args.signature or args.manifest.with_name(
        args.manifest.name + ".sig"
    )
    if args.signature_only and args.trusted_keys is not None:
        parser.error("--signature-only cannot be combined with --trusted-keys")
    trusted_keys_path = None if args.signature_only else (
        args.trusted_keys
        or args.manifest.parent / "runtime_manifest_keys.json"
    )
    sign_runtime_manifest(
        manifest_path=args.manifest,
        private_key_path=args.private_key,
        key_id=args.key_id,
        signature_path=signature_path,
        trusted_keys_path=trusted_keys_path,
        private_key_password=password,
    )
    keys_message = str(trusted_keys_path) if trusted_keys_path else "unchanged"
    print(f"RUNTIME_MANIFEST_SIGNED signature={signature_path} keys={keys_message}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
