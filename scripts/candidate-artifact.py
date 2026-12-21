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
from contextlib import ExitStack
from pathlib import Path
from typing import NoReturn

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.ci_constants import ARTIFACT_RETRY_DELAY_SECONDS, GITHUB_HTTP_TIMEOUT_SECONDS
from source_evidence import Rejected, decode_json

REPOSITORY = "onesyue/yueto-ci"
RUN_ID = re.compile(r"[1-9][0-9]*")
SERVICE = re.compile(r"[a-z0-9][a-z0-9-]*")
SAFE_OUTPUT = re.compile(r"[A-Za-z0-9_.:*-]+")
RETRYABLE = {"no handoff artifact for this run", "artifact list is unreadable"}


def _open_handoff(name: str, flags: int) -> int:
    """Pin each directory before opening the next component without following links."""
    path = Path(name)
    if not path.name or ".." in path.parts or "\\" in name:
        raise Rejected("unsafe handoff path")
    # macOS exposes its system temporary directories via /var and /tmp links.
    if sys.platform == "darwin" and path.parts[:2] in (("/", "var"), ("/", "tmp")):
        path = Path("/private", *path.parts[1:])
    with ExitStack() as stack:
        parent = None
        for part in path.parts[:-1]:
            parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
        return os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o666, dir_fd=parent)


class _JsonParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse can include arbitrary argument values in usage diagnostics.
        print(json.dumps({"ok": False, "checked": 0, "errors": ["invalid command arguments"]}))
        self.exit(2)


def load_artifacts(path: Path | None, run_id: str) -> list:
    if path is not None:
        with open(path, "rb", opener=_open_handoff) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise Rejected("artifact list must be a regular file")
            raw = decode_json(stream.read())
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
    if (not isinstance(name, str) or not name.strip() or not name.isprintable()
            or name in {".", ".."} or "/" in name or "\\" in name):
        raise Rejected("invalid artifact name")
    if not isinstance(item.get("expired"), bool):
        raise Rejected("invalid artifact expiry flag")
    if item["expired"]:
        return None
    return name


def _attempt_number(value: str) -> int:
    if not RUN_ID.fullmatch(value):
        raise Rejected("invalid run attempt")
    try:
        return int(value)
    except ValueError:
        raise Rejected("invalid run attempt") from None


def _attempt(name: str, *, family: str, run_id: str, service: str | None) -> int | None:
    if family == "candidate":
        prefix = f"candidate-{run_id}-"
        if not name.startswith(prefix):
            return None
        attempt, _, candidate_service = name[len(prefix):].partition("-")
        if candidate_service != service:
            return None
    elif family == "admission":
        prefix = f"ops-admission-{run_id}-"
        if not name.startswith(prefix):
            return None
        attempt = name[len(prefix):]
    else:
        raise ValueError("unknown handoff family")
    return _attempt_number(attempt)


def _verify_metadata(item: dict, run_id: str, *, live: bool) -> None:
    # Offline lists may omit the archive digest. The download verifies the bytes.
    if live or "digest" in item:
        digest = item.get("digest")
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise Rejected("invalid handoff artifact digest")
    if "workflow_run" in item:
        workflow = item["workflow_run"]
        if (not isinstance(workflow, dict) or type(workflow.get("id")) is not int
                or str(workflow["id"]) != run_id):
            raise Rejected("invalid handoff workflow run")
        sha = workflow.get("head_sha")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise Rejected("invalid handoff workflow SHA")
        if live and "GITHUB_SHA" in os.environ and sha != os.environ["GITHUB_SHA"]:
            raise Rejected("handoff workflow SHA differs from current run")


def select(artifacts: list, *, family: str, run_id: str,
           run_attempt: int, service: str | None, live: bool = False) -> dict[str, str]:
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
    attempts: set[int] = set()
    for item in artifacts:
        name = _name(item)
        if name is None:
            continue
        attempt = _attempt(name, family=family, run_id=run_id, service=service)
        if attempt is None:
            continue
        _verify_metadata(item, run_id, live=live)
        if attempt in attempts:
            raise ValueError("duplicate handoff artifact")
        attempts.add(attempt)
    eligible = [attempt for attempt in attempts if attempt <= run_attempt]
    if not eligible:
        raise ValueError("no handoff artifact for this run")
    chosen = max(eligible)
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
    run_attempt = _attempt_number(args.run_attempt)
    # Only live lookups can change between retries.
    retries = 2 if args.artifacts is None else 0
    while True:
        try:
            artifacts = load_artifacts(args.artifacts, args.run_id)
            selected = select(artifacts, family=args.family, run_id=args.run_id,
                              run_attempt=run_attempt, service=args.service, live=args.artifacts is None)
            return selected, len(artifacts)
        except ValueError as error:
            if not retries or str(error) not in RETRYABLE:
                raise
            retries -= 1
            time.sleep(ARTIFACT_RETRY_DELAY_SECONDS)


def main() -> int:
    json_mode = "--json" in sys.argv[1:]
    parser_type = _JsonParser if json_mode else argparse.ArgumentParser
    parser = parser_type(description=__doc__, add_help=not json_mode, allow_abbrev=False)
    parser.add_argument("operation", choices=("select",))
    parser.add_argument("--family", required=True, choices=("admission", "candidate"))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--run-attempt", required=True)
    parser.add_argument("--service", default=None)
    parser.add_argument("--artifacts", type=Path)
    parser.add_argument("--json", action="store_true", help="report verification without the artifact name")
    args = parser.parse_args()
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
