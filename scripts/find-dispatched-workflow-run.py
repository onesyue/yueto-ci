#!/usr/bin/env python3
"""Return the new workflow run id whose display title matches TITLE.

Reads before-runs.json and after-runs.json under RUNNER_TEMP (gh run list
--json databaseId,displayTitle). Prints the single new matching databaseId, or
nothing if it is not unique yet. Exit 0 in either case so the caller can
retry; exit 2 only on malformed input.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def load_runs(path: Path) -> list[dict]:
    try:
        payload = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ValueError(f"malformed run list {path.name}: cannot read JSON") from exc
    if not isinstance(payload, list):
        raise ValueError(f"malformed run list {path.name}: expected a JSON array")
    # gh can return a flat list or a list of pages. Never mix the two.
    if payload and all(isinstance(page, list) for page in payload):
        payload = [row for page in payload for row in page]
    runs = {}
    for index, row in enumerate(payload):
        if not isinstance(row, dict):
            raise ValueError(f"malformed run list {path.name}: entry {index} must be an object")
        run_id = row.get("databaseId")
        title = row.get("displayTitle")
        if type(run_id) is not int or run_id < 1 or not isinstance(title, str) or not title.strip():
            raise ValueError(f"malformed run list {path.name}: entry {index} needs a run id and title")
        if runs.setdefault(run_id, row)["displayTitle"] != title:
            raise ValueError(f"malformed run list {path.name}: conflicting titles for one run")
    return list(runs.values())


def matching_ids(title: str, before: list[dict], after: list[dict]) -> set[int]:
    seen = {row["databaseId"] for row in before}
    return {
        row["databaseId"]
        for row in after
        if row["displayTitle"] == title and row["databaseId"] not in seen
    }


def find_run(title: str, before: list[dict], after: list[dict]) -> int | None:
    """Match an exact title in snapshots validated by load_runs."""
    matches = matching_ids(title, before, after)
    return matches.pop() if len(matches) == 1 else None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--json", action="store_true", help="report lookup counts and outcome without titles")
    args = parser.parse_args(argv)
    title = os.environ.get("TITLE", "")
    runner_temp = os.environ.get("RUNNER_TEMP", "")
    if not title.strip() or not runner_temp or not Path(runner_temp).is_dir():
        if args.json:
            print(json.dumps({"error": "missing-input"}))
        else:
            print("TITLE and RUNNER_TEMP are required", file=sys.stderr)
        return 2
    temp = Path(runner_temp)
    try:
        before = load_runs(temp / "before-runs.json")
        after = load_runs(temp / "after-runs.json")
    except ValueError as exc:
        if args.json:
            print(json.dumps({"error": "malformed-run-list"}))
        else:
            print(exc, file=sys.stderr)
        return 2
    matches = matching_ids(title, before, after)
    run_id = next(iter(matches)) if len(matches) == 1 else None
    if args.json:
        reason = "unique" if run_id else "ambiguous" if matches else "no-match"
        print(json.dumps({"before": len(before), "after": len(after), "matches": len(matches),
                          "run_id": run_id, "reason": reason}, sort_keys=True))
    elif run_id is not None:
        print(run_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
