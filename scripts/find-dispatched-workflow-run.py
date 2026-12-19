#!/usr/bin/env python3
"""Return the new workflow run id whose display title matches TITLE.

Reads before-runs.json and after-runs.json under RUNNER_TEMP (gh run list
--json databaseId,displayTitle). Prints the single new matching databaseId, or
nothing if it is not unique yet. Exit 0 in either case so the caller can
retry; exit 2 only on malformed input.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def load_runs(path: Path) -> list[dict]:
    try:
        payload = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ValueError(f"malformed run list {path}: {exc}") from exc
    if not isinstance(payload, list):
        raise ValueError(f"malformed run list {path}: expected a JSON array")
    for index, row in enumerate(payload):
        if not isinstance(row, dict):
            raise ValueError(f"malformed run list {path}: entry {index} must be an object")
        run_id = row.get("databaseId")
        title = row.get("displayTitle")
        if type(run_id) is not int or run_id < 1 or not isinstance(title, str) or not title:
            raise ValueError(f"malformed run list {path}: entry {index} needs a run id and title")
    return payload


def find_run(title: str, before: list[dict], after: list[dict]) -> int | None:
    """Match an exact title in snapshots validated by load_runs."""
    seen = {row["databaseId"] for row in before}
    matches = [
        row["databaseId"]
        for row in after
        if row["displayTitle"] == title and row["databaseId"] not in seen
    ]
    if len(matches) != 1:
        return None
    return matches[0]


def main() -> int:
    title = os.environ.get("TITLE", "")
    runner_temp = os.environ.get("RUNNER_TEMP", "")
    if not title or not runner_temp or not Path(runner_temp).is_dir():
        print("TITLE and RUNNER_TEMP are required", file=sys.stderr)
        return 2
    temp = Path(runner_temp)
    try:
        run_id = find_run(title, load_runs(temp / "before-runs.json"), load_runs(temp / "after-runs.json"))
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    if run_id is not None:
        print(run_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
