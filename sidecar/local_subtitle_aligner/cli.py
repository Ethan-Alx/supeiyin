from __future__ import annotations

import argparse
import json
from pathlib import Path

from .gui import launch_gui
from .runtime import ResourceManager
from .worker import AlignmentJobConfig, JsonlProgressWriter, run_alignment_job


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="InkForge local subtitle aligner")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("gui", help="Launch desktop UI")

    p = sub.add_parser("resources", help="Print runtime resource status")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("align", help="Run an alignment job")
    p.add_argument("--audio", required=True)
    p.add_argument("--text", required=True)
    p.add_argument("--out-dir", required=True)
    p.add_argument("--name", default="subtitle")
    p.add_argument("--language", default="auto")
    p.add_argument("--profile", default="balanced", choices=["fast", "balanced", "accurate"])
    p.add_argument("--progress", default="")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command or args.command == "gui":
        launch_gui()
        return 0
    if args.command == "resources":
        manager = ResourceManager()
        statuses = manager.scan()
        data = {
            key: {
                "state": status.state,
                "path": str(status.path),
                "required": status.required,
                "message": status.message,
            }
            for key, status in statuses.items()
        }
        print(json.dumps(data, ensure_ascii=False, indent=2) if args.json else data)
        return 0
    if args.command == "align":
        out_dir = Path(args.out_dir)
        progress = Path(args.progress) if args.progress else out_dir / f"{args.name}.progress.jsonl"
        result = run_alignment_job(
            AlignmentJobConfig(
                audio_path=Path(args.audio),
                text_path=Path(args.text),
                output_dir=out_dir,
                output_basename=args.name,
                language=args.language,
                model_profile=args.profile,
            ),
            writer=JsonlProgressWriter(progress),
        )
        print(result.message)
        return 0 if result.status == "completed" else 1
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
