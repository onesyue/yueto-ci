#!/usr/bin/env python3
"""Bind the verified candidate digest to one immutable workflow handoff."""

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.policy_cli import HandoffError, PolicyParser, run_handoff
from source_evidence import Rejected, decode_json


def identity() -> dict[str, str | int]:
    patterns = {
        "service": ("CANDIDATE_SERVICE", r"[a-z0-9][a-z0-9-]*"),
        "repository": ("CANDIDATE_REPOSITORY", r"onesyue/[A-Za-z0-9._-]+"),
        "source_sha": ("CANDIDATE_SOURCE_SHA", r"[0-9a-f]{40}"),
        "workflow_sha": ("GITHUB_SHA", r"[0-9a-f]{40}"),
        "run_id": ("GITHUB_RUN_ID", r"[1-9][0-9]*"),
        "run_attempt": ("GITHUB_RUN_ATTEMPT", r"[1-9][0-9]*"),
    }
    record: dict[str, str | int] = {"schema": 1}
    for key, (variable, pattern) in patterns.items():
        value = os.environ.get(variable, "")
        if not re.fullmatch(pattern, value):
            raise ValueError(f"invalid candidate identity: {key}")
        record[key] = value
    record["image"] = f"ghcr.io/onesyue/{record['service']}"
    return record


def digest(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise HandoffError("invalid_digest", "invalid immutable candidate digest")
    return value


def admitted_record(record: dict, expected: dict) -> dict:
    """A later publish attempt may read the receipt from the attempt that built it."""
    built = os.environ.get("CANDIDATE_BUILT_ATTEMPT", "")
    if built == "":
        return record
    if re.fullmatch(r"[1-9][0-9]*", built) is None:
        raise ValueError("invalid candidate built attempt")
    current = expected["run_attempt"]
    if not isinstance(current, str) or int(built) > int(current):
        raise ValueError("candidate built attempt is newer than this publish")
    if record.get("run_attempt") != built:
        raise ValueError("candidate receipt identity differs from admitted plan")
    admitted = dict(record)
    admitted["run_attempt"] = current
    return admitted


def read_receipt(path: Path, expected: dict) -> str:
    record = decode_json(path.read_bytes())
    if not isinstance(record, dict):
        raise Rejected("candidate receipt must be an object")
    # True and 1.0 compare equal to the integer schema version in Python.
    if type(record.get("schema")) is not int or record["schema"] != expected["schema"]:
        raise Rejected("invalid candidate receipt schema")
    value = digest(record.pop("digest", None))
    if admitted_record(record, expected) != expected:
        raise ValueError("candidate receipt identity differs from admitted plan")
    pinned = os.environ.get("CANDIDATE_DIGEST")
    if pinned is not None and value != digest(pinned):
        raise HandoffError("digest_mismatch", "candidate receipt digest differs from expected digest")
    return value


def process_receipt(args) -> dict[str, str]:
    expected = identity()
    if args.operation == "write":
        expected["digest"] = digest(os.environ.get("CANDIDATE_DIGEST"))
        # Each run/attempt/service is emitted once, after all candidate gates.
        with args.path.open("x", encoding="utf-8") as stream:
            json.dump(expected, stream, sort_keys=True)
            stream.write("\n")
        return {}
    return {"digest": read_receipt(args.path, expected)}


def main() -> int:
    parser = PolicyParser(__doc__)
    parser.add_argument("operation", choices=("write", "read"))
    parser.add_argument("path", type=Path)
    return run_handoff(parser.parse_args(), process_receipt, "candidate receipt")


if __name__ == "__main__":
    sys.exit(main())
