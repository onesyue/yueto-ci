#!/usr/bin/env python3
"""Select the attempt that stored one verified handoff artifact.

``gh run rerun --failed`` starts a new attempt of the same run. The build and
plan jobs keep the uploads from the attempt that produced them. Publish and
evidence must read that attempt, and must not invent a name for a missing one.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import (
    ARTIFACT_RETRY_DELAY_SECONDS,
    GITHUB_HTTP_TIMEOUT_SECONDS,
)

REPOSITORY = "onesyue/yueto-ci"
RUN_ID = re.compile(r"[1-9][0-9]*")
SERVICE = re.compile(r"[a-z0-9][a-z0-9-]*")
SAFE_OUTPUT = re.compile(r"[A-Za-z0-9_.:*-]+")
RETRYABLE = {"no handoff artifact for this run", "artifact list is unreadable"}


def unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate artifact JSON field")
    return result


def invalid_constant(_value: str) -> None:
    raise ValueError("invalid artifact JSON number")


def load_artifacts(path: Path | None, run_id: str) -> list:
    if path is not None:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("artifact input must be a regular file")
            raw = json.load(stream, object_pairs_hook=unique_object, parse_constant=invalid_constant)
        if isinstance(raw, dict):
            raw = raw.get("artifacts")
        if not isinstance(raw, list):
            raise ValueError("artifact list is not a list")
        return raw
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
        page = json.loads(line, object_pairs_hook=unique_object, parse_constant=invalid_constant)
        if type(page) is not list:
            raise ValueError("artifact page is not a list")
        items.extend(page)
    return items


def _name(item: object) -> str | None:
    if type(item) is not dict:
        raise ValueError("artifact entry is not an object")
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
        if type(item.get("expired")) is not bool:
            raise ValueError("artifact expired flag must be a boolean")
        if item["expired"]:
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


def emit(selected: dict[str, str]) -> None:
    for key in ("built_attempt", "name"):
        value = selected[key]
        if SAFE_OUTPUT.fullmatch(value) is None:
            raise ValueError("refusing to emit an unexpected handoff value")
        print(f"{key}={value}")


def resolve(args: argparse.Namespace) -> dict[str, str]:
    if RUN_ID.fullmatch(args.run_attempt) is None:
        raise ValueError("invalid run attempt")
    run_attempt = int(args.run_attempt)
    retries = 2 if args.artifacts is None else 0
    while True:
        try:
            return select(load_artifacts(args.artifacts, args.run_id), family=args.family,
                          run_id=args.run_id, run_attempt=run_attempt, service=args.service)
        except ValueError as error:
            if not retries or str(error) not in RETRYABLE:
                raise
            retries -= 1
            time.sleep(ARTIFACT_RETRY_DELAY_SECONDS)


def diagnostic(stage: str, code: int, **details: str) -> int:
    print(json.dumps({"check": "candidate-artifact", "stage": stage, "ok": code == 0,
                      "exit_code": code, "details": details}, sort_keys=True))
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, exit_on_error="--json" not in sys.argv[1:])
    parser.add_argument("operation", choices=("select",))
    parser.add_argument("--family", required=True, choices=("admission", "candidate"))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--run-attempt", required=True)
    parser.add_argument("--service", default=None)
    parser.add_argument("--artifacts", type=Path)
    parser.add_argument("--json", action="store_true", help="Report the selection as JSON")
    try:
        args = parser.parse_args()
    except argparse.ArgumentError:
        return diagnostic("arguments", 2, error="invalid arguments")
    try:
        selected = resolve(args)
        if args.json:
            return diagnostic(args.operation, 0, **selected)
        emit(selected)
        return 0
    except (ValueError, OSError, RecursionError, subprocess.TimeoutExpired) as error:
        if args.json:
            if isinstance(error, (json.JSONDecodeError, UnicodeError, RecursionError)):
                reason = "invalid artifact JSON"
            elif isinstance(error, OSError):
                reason = error.strerror or "artifact list is unreadable"
            elif isinstance(error, subprocess.TimeoutExpired):
                reason = "artifact request timed out"
            else:
                reason = str(error)
            return diagnostic(args.operation, 1, error=reason)
        raise SystemExit(f"handoff artifact refused: {error}") from error


if __name__ == "__main__":
    raise SystemExit(main())
