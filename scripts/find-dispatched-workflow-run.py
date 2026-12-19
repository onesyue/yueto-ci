#!/usr/bin/env python3
"""Return the new workflow run id whose display title matches TITLE.

Expects BEFORE_RUNS_JSON and AFTER_RUNS_JSON (gh run list --json
databaseId,displayTitle). Prints the single new matching databaseId, or
nothing if it is not unique yet. Exit 0 in either case so the caller can
retry; exit 2 only on malformed input.
With --json, report counts and the selected numeric id without the title.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def valid_runs(rows: object) -> bool:
    return isinstance(rows, list) and all(
        isinstance(row, dict)
        and type(row.get("databaseId")) is int
        and row["databaseId"] > 0
        and isinstance(row.get("displayTitle"), str)
        for row in rows
    )


def load_runs(path: Path) -> list[dict]:
    payload = json.loads(path.read_text())
    if not valid_runs(payload):
        raise ValueError("运行列表格式无效")
    return payload


def find_run(title: str, before: list[dict], after: list[dict]) -> int | None:
    if not title.strip() or not valid_runs(before) or not valid_runs(after):
        return None
    seen = {row["databaseId"] for row in before}
    matches = [
        row["databaseId"] for row in after if row["displayTitle"] == title and row["databaseId"] not in seen
    ]
    return matches[0] if len(matches) == 1 else None


def main(argv: list[str] | None = None) -> int:
    as_json = "--json" in (sys.argv[1:] if argv is None else argv)

    def invalid(error: str) -> int:
        if as_json:
            print(json.dumps({"ok": False, "error": error}, ensure_ascii=False, sort_keys=True))
        else:
            print(error, file=sys.stderr)
        return 2

    title = os.environ.get("TITLE", "")
    temp = os.environ.get("RUNNER_TEMP", "")
    if not title.strip() or not temp.strip() or not Path(temp).is_dir():
        return invalid(
            "请设置有效的 TITLE 和 RUNNER_TEMP" if as_json else "TITLE and RUNNER_TEMP are required"
        )
    try:
        before = load_runs(Path(temp) / "before-runs.json")
        after = load_runs(Path(temp) / "after-runs.json")
    except (OSError, ValueError, RecursionError):
        return invalid("无法读取运行列表或列表格式错误")
    run_id = find_run(title, before, after)
    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "before_count": len(before),
                    "after_count": len(after),
                    "run_id": run_id,
                },
                sort_keys=True,
            )
        )
    elif run_id is not None:
        print(run_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
