from __future__ import annotations

import json
import sqlite3
from pathlib import Path


def main() -> None:
    root = Path("/root/autodl-tmp")
    for db in root.rglob("*.db"):
        if any(part.startswith(".") for part in db.relative_to(root).parts):
            continue
        try:
            connection = sqlite3.connect(db)
            tables = [
                row[0]
                for row in connection.execute(
                    "select name from sqlite_master where type='table'"
                )
            ]
            interesting: list[dict[str, object]] = []
            for table in tables:
                columns = [
                    row[1]
                    for row in connection.execute(f"pragma table_info({table})")
                ]
                haystack = [table, *columns]
                if any(
                    needle in str(item).lower()
                    for item in haystack
                    for needle in (
                        "azure",
                        "key",
                        "region",
                        "voice",
                        "tts",
                        "credential",
                    )
                ):
                    count = connection.execute(f"select count(*) from {table}").fetchone()[0]
                    interesting.append(
                        {"table": table, "columns": columns, "count": count}
                    )
            if interesting:
                print(
                    json.dumps(
                        {"db": str(db), "tables": interesting},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                )
        except Exception:
            continue


if __name__ == "__main__":
    main()
