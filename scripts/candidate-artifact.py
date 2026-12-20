#!/usr/bin/env python3
"""Select the attempt that stored one verified handoff artifact.

``gh run rerun --failed`` starts a new attempt of the same run. The build and
plan jobs keep the uploads from the attempt that produced them. Publish and
evidence must read that attempt, and must not invent a name for a missing one.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.ci_constants import ARTIFACT_RETRY_DELAY_SECONDS, GITHUB_HTTP_TIMEOUT_SECONDS
from source_evidence import Rejected, decode_json

REPOSITORY = "onesyue/yueto-ci"
RUN_ID = re.compile(r"[1-9][0-9]*")
SERVICE = re.compile(r"[a-z0-9][a-z0-9-]*")
SAFE_OUTPUT = re.compile(r"[A-Za-z0-9_.:*-]+")
RETRYABLE = {"no handoff artifact for this run", "artifact list is unreadable"}


def load_artifacts(path: Path | None, run_id: str) -> list:
    if path is not None:
        raw = decode_json(path.read_bytes())
        if isinstance(raw, dict):
            if "artifacts" not in raw:
                raise Rejected("missing artifacts field")
            raw = raw["artifacts"]
        if not isinstance(raw, list):
            raise Rejected("artifact list is not a list")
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
        page = decode_json(line)
        if not isinstance(page, list):
            raise Rejected("artifact page is not a list")
        items.extend(page)
    return items


def _name(item: object) -> str | None:
    if not isinstance(item, dict):
        raise Rejected("artifact entry is not an object")
    name = item.get("name")
    if not isinstance(name, str) or not name.strip() or "\n" in name or "\r" in name:
        raise Rejected("invalid artifact name")
    if not isinstance(item.get("expired"), bool):
        raise Rejected("invalid artifact expiry flag")
    if item["expired"]:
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
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise ValueError("invalid run id")
    if type(run_attempt) is not int or run_attempt < 1:
        raise ValueError("invalid run attempt")
    if family == "candidate":
        if not isinstance(service, str) or SERVICE.fullmatch(service) is None:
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
        # Offline lists may omit the archive digest. The download verifies the bytes.
        if "digest" in item:
            digest = item["digest"]
            if not isinstance(digest, str) or not re.fullmatch(
                r"sha256:[0-9a-f]{64}", digest
            ):
                raise Rejected("invalid handoff artifact digest")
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


def resolve(args: argparse.Namespace) -> tuple[dict[str, str], int]:
    if RUN_ID.fullmatch(args.run_attempt) is None:
        raise ValueError("invalid run attempt")
    run_attempt = int(args.run_attempt)
    # Only live lookups can change between retries.
    retries = 2 if args.artifacts is None else 0
    while True:
        try:
            artifacts = load_artifacts(args.artifacts, args.run_id)
            selected = select(artifacts, family=args.family, run_id=args.run_id,
                              run_attempt=run_attempt, service=args.service)
            return selected, len(artifacts)
        except ValueError as error:
            if not retries or str(error) not in RETRYABLE:
                raise
            retries -= 1
            time.sleep(ARTIFACT_RETRY_DELAY_SECONDS)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, exit_on_error="--json" not in sys.argv[1:])
    parser.add_argument("operation", choices=("select",))
    parser.add_argument("--family", required=True, choices=("admission", "candidate"))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--run-attempt", required=True)
    parser.add_argument("--service", default=None)
    parser.add_argument("--artifacts", type=Path)
    parser.add_argument("--json", action="store_true", help="report verification without the artifact name")
    try:
        args = parser.parse_args()
    except argparse.ArgumentError:
        print(json.dumps({"ok": False, "checked": 0, "errors": ["invalid command arguments"]}))
        return 2
    try:
        selected, checked = resolve(args)
        if args.json:
            print(json.dumps({"ok": True, "checked": checked, "errors": [],
                              "built_attempt": selected["built_attempt"]}))
        else:
            emit(selected)
        return 0
    except (OSError, UnicodeError, subprocess.SubprocessError):
        message = "artifact list is unreadable"
    except ValueError as error:
        message = str(error)
    if args.json:
        print(json.dumps({"ok": False, "checked": 0, "errors": [message]}))
    else:
        print(f"handoff artifact refused: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
