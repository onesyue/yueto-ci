#!/usr/bin/env python3
"""Select the attempt that stored one verified handoff artifact.

``gh run rerun --failed`` starts a new attempt of the same run. The build and
plan jobs keep the uploads from the attempt that produced them. Publish and
evidence must read that attempt, and must not invent a name for a missing one.

Use --artifacts LIST.json --receipt candidate.json for an offline consistency
check. An upload's archive digest is distinct from the receipt's image digest.
"""

from __future__ import annotations

import argparse
import json
import re
import runpy
import subprocess
import sys
import time
from pathlib import Path

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import ARTIFACT_RETRY_DELAY_SECONDS, GITHUB_HTTP_TIMEOUT_SECONDS

REPOSITORY = "onesyue/yueto-ci"
RUN_ID = re.compile(r"[1-9][0-9]*")
SERVICE = re.compile(r"[a-z0-9][a-z0-9-]*")
SAFE_OUTPUT = re.compile(r"[A-Za-z0-9_.:*-]+")
RETRYABLE = {"no handoff artifact for this run", "artifact list is unreadable"}


def fetch_artifacts(run_id: str) -> list:
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("invalid run id")
    proc = subprocess.run(
        ["gh", "api", "--paginate",
         f"repos/{REPOSITORY}/actions/runs/{run_id}/artifacts",
         "--jq", ".artifacts"],
        check=False, capture_output=True, text=True, timeout=GITHUB_HTTP_TIMEOUT_SECONDS)
    if proc.returncode != 0:
        raise ValueError("artifact list is unreadable")
    items: list = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        page = json.loads(line)
        if not isinstance(page, list):
            raise ValueError("artifact page is not a list")
        items.extend(page)
    return items


def _name(item: object) -> str | None:
    if not isinstance(item, dict):
        raise ValueError("artifact entry is not an object")
    if item.get("expired") is True:
        return None
    name = item.get("name")
    if not isinstance(name, str) or "\n" in name or "\r" in name:
        return None
    return name


def _attempt(name: str, *, family: str, run_id: str, service: str | None) -> int | None:
    if family == "candidate":
        prefix = f"candidate-{run_id}-"
        suffix = f"-{service}"
        if not (name.startswith(prefix) and name.endswith(suffix)):
            return None
        attempt = name[len(prefix):-len(suffix)]
    elif family == "admission":
        prefix = f"ops-admission-{run_id}-"
        if not name.startswith(prefix):
            return None
        attempt = name[len(prefix):]
    else:
        raise ValueError("unknown handoff family")
    if not RUN_ID.fullmatch(attempt):
        return None
    return int(attempt)


def select(artifacts: list, *, family: str, run_id: str,
           run_attempt: int, service: str | None) -> dict[str, str]:
    if family not in {"admission", "candidate"}:
        raise ValueError("unknown handoff family")
    if not RUN_ID.fullmatch(run_id) or run_attempt < 1:
        raise ValueError("invalid run id")
    if family == "candidate":
        if service is None or SERVICE.fullmatch(service) is None:
            raise ValueError("invalid candidate service")
    elif service is not None:
        raise ValueError("admission selection has no service")
    seen: set[str] = set()
    counts: dict[int, int] = {}
    for item in artifacts:
        name = _name(item)
        if name is None:
            continue
        attempt = _attempt(name, family=family, run_id=run_id, service=service)
        if attempt is None:
            continue
        if name in seen:
            raise ValueError("duplicate handoff artifact")
        seen.add(name)
        counts[attempt] = counts.get(attempt, 0) + 1
        if counts[attempt] > 1:
            raise ValueError("duplicate handoff artifact")
    eligible = [attempt for attempt in counts if attempt <= run_attempt]
    if not eligible:
        raise ValueError("no handoff artifact for this run")
    chosen = run_attempt if run_attempt in counts else max(eligible)
    if family == "candidate":
        selected = f"candidate-{run_id}-{chosen}-{service}"
    else:
        selected = f"ops-admission-{run_id}-{chosen}"
    return {"built_attempt": str(chosen), "name": selected}


def select_offline(path: Path, receipt: Path | None, *, family: str, run_id: str,
                   run_attempt: int, service: str | None) -> dict:
    # The workflow scripts have hyphenated names. Load the adjacent validator
    # by path, independently of the directory containing the supplied files.
    reader = runpy.run_path(str(Path(__file__).resolve().with_name("candidate-receipt.py")))
    items = reader["load_json"](path)
    if isinstance(items, dict):
        items = items.get("artifacts")
    if not isinstance(items, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("expired", False), bool)
        for item in items
    ):
        raise ValueError("invalid local artifact list")
    selected = select(items, family=family, run_id=run_id, run_attempt=run_attempt, service=service)
    if receipt is None:
        return selected
    record = reader["read_receipt"](receipt)
    if (record["run_id"] != run_id or record["service"] != service
            or record["run_attempt"] != selected["built_attempt"]):
        raise ValueError("candidate receipt differs from selected artifact")
    item = next(item for item in items if _name(item) == selected["name"])
    if "workflow_run" in item:
        run = item["workflow_run"]
        if (not isinstance(run, dict) or str(run.get("id")) != run_id
                or run.get("head_sha") != record["workflow_sha"]):
            raise ValueError("artifact workflow differs from candidate receipt")
    return {**selected, **record}


def emit(selected: dict, as_json: bool) -> None:
    for key in ("built_attempt", "name"):
        if SAFE_OUTPUT.fullmatch(selected[key]) is None:
            raise ValueError("refusing to emit an unexpected handoff value")
    if as_json:
        print(json.dumps(selected, sort_keys=True))
    else:
        print(f"built_attempt={selected['built_attempt']}")
        print(f"name={selected['name']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("select",))
    parser.add_argument("--family", required=True, choices=("admission", "candidate"))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--run-attempt", required=True)
    parser.add_argument("--service", default=None)
    parser.add_argument("--artifacts", type=Path, help="use a local artifact list instead of GitHub")
    parser.add_argument("--receipt", type=Path, help="verify candidate.json against the local selection")
    parser.add_argument("--json", action="store_true", help="print the selection and any verified receipt as JSON")
    args = parser.parse_args()
    if args.receipt is not None and (args.artifacts is None or args.family != "candidate"):
        parser.error("--receipt requires --family candidate and --artifacts")
    if RUN_ID.fullmatch(args.run_attempt) is None:
        raise ValueError("invalid run attempt")
    run_attempt = int(args.run_attempt)
    if args.artifacts is not None:
        emit(select_offline(args.artifacts, args.receipt, family=args.family,
                            run_id=args.run_id, run_attempt=run_attempt, service=args.service), args.json)
        return
    last: Exception | None = None
    for attempt in range(1, 4):
        try:
            emit(select(fetch_artifacts(args.run_id), family=args.family,
                        run_id=args.run_id, run_attempt=run_attempt, service=args.service), args.json)
            return
        except ValueError as error:
            last = error
            if str(error) not in RETRYABLE or attempt == 3:
                break
            time.sleep(ARTIFACT_RETRY_DELAY_SECONDS)
    raise ValueError(str(last) if last else "no handoff artifact for this run")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, json.JSONDecodeError) as error:
        raise SystemExit(f"handoff artifact refused: {error}") from error
