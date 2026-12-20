#!/usr/bin/env python3
"""Select the attempt that stored one verified handoff artifact.

``gh run rerun --failed`` starts a new attempt of the same run. The build and
plan jobs keep the uploads from the attempt that produced them. Publish and
evidence must read that attempt, and must not invent a name for a missing one.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.ci_constants import ARTIFACT_RETRY_DELAY_SECONDS, GITHUB_HTTP_TIMEOUT_SECONDS
from lib.policy_cli import HandoffError, PolicyParser, run_handoff
from source_evidence import Rejected, decode_json

REPOSITORY = "onesyue/yueto-ci"
RUN_ID = re.compile(r"[1-9][0-9]*")
SERVICE = re.compile(r"[a-z0-9][a-z0-9-]*")
SAFE_OUTPUT = re.compile(r"[A-Za-z0-9_.:*-]+")
RETRYABLE = {"missing_artifact", "list_unavailable"}


def load_artifacts(path: Path | None, run_id: str) -> list:
    if path is not None:
        raw = decode_json(path.read_bytes())
        if isinstance(raw, dict):
            raw = raw.get("artifacts")
        if not isinstance(raw, list):
            raise Rejected("artifact list is not a list")
        return raw
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("invalid run id")
    try:
        proc = subprocess.run(
            ["gh", "api", "--paginate",
             f"repos/{REPOSITORY}/actions/runs/{run_id}/artifacts",
             "--jq", ".artifacts"],
            check=False, capture_output=True, timeout=GITHUB_HTTP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise HandoffError("list_unavailable", "artifact list is unreadable") from None
    if proc.returncode != 0:
        raise HandoffError("list_unavailable", "artifact list is unreadable")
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
           run_attempt: int, service: str | None, require_digest: bool) -> dict[str, str]:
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
        if require_digest or "digest" in item:
            digest = item.get("digest")
            if not isinstance(digest, str) or not re.fullmatch(
                r"sha256:[0-9a-f]{64}", digest
            ):
                raise HandoffError("invalid_digest", "invalid handoff artifact digest")
        if name in seen:
            raise HandoffError("duplicate_artifact", "duplicate handoff artifact")
        seen.add(name)
        counts[attempt] = counts.get(attempt, 0) + 1
        if counts[attempt] > 1:
            raise HandoffError("duplicate_artifact", "duplicate handoff artifact")
    eligible = [attempt for attempt in counts if attempt <= run_attempt]
    if not eligible:
        raise HandoffError("missing_artifact", "no handoff artifact for this run")
    chosen = run_attempt if run_attempt in counts else max(eligible)
    if family == "candidate":
        selected = f"candidate-{run_id}-{chosen}-{service}"
    else:
        selected = f"ops-admission-{run_id}-{chosen}"
    outputs = {"built_attempt": str(chosen), "name": selected}
    if not all(SAFE_OUTPUT.fullmatch(value) for value in outputs.values()):
        raise ValueError("refusing to emit an unexpected handoff value")
    return outputs


def select_handoff(args) -> dict[str, str]:
    if RUN_ID.fullmatch(args.run_attempt) is None:
        raise ValueError("invalid run attempt")
    run_attempt = int(args.run_attempt)
    online = args.artifacts is None
    attempt = 1
    while True:
        try:
            return select(
                load_artifacts(args.artifacts, args.run_id),
                family=args.family, run_id=args.run_id, run_attempt=run_attempt,
                service=args.service, require_digest=online,
            )
        except HandoffError as error:
            if not online or error.code not in RETRYABLE or attempt == 3:
                raise
            attempt += 1
            time.sleep(ARTIFACT_RETRY_DELAY_SECONDS)


def main() -> int:
    parser = PolicyParser(__doc__)
    parser.add_argument("operation", choices=("select",))
    parser.add_argument("--family", required=True, choices=("admission", "candidate"))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--run-attempt", required=True)
    parser.add_argument("--service", default=None)
    parser.add_argument("--artifacts", type=Path)
    return run_handoff(parser.parse_args(), select_handoff, "handoff artifact")


if __name__ == "__main__":
    sys.exit(main())
