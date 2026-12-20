#!/usr/bin/env python3
"""Bind the verified candidate digest to one immutable workflow handoff."""

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path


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
        raise ValueError("invalid immutable candidate digest")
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
    if str(record.get("run_attempt")) != built:
        raise ValueError("candidate receipt identity differs from admitted plan")
    admitted = dict(record)
    admitted["run_attempt"] = current
    return admitted


def unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate candidate receipt field")
    return result


def read_receipt(path: Path, expected: dict) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("candidate receipt must be a regular file")
        record = json.load(stream, object_pairs_hook=unique_object)
    if type(record) is not dict:
        raise ValueError("candidate receipt must be an object")
    value = digest(record.pop("digest", None))
    # JSON true and 1.0 compare equal to the integer schema version in Python.
    if type(record.get("schema")) is not int or admitted_record(record, expected) != expected:
        raise ValueError("candidate receipt identity differs from admitted plan")
    return value


def diagnostic(stage: str, code: int, **details: object) -> int:
    print(json.dumps({"check": "candidate-receipt", "stage": stage, "ok": code == 0,
                      "exit_code": code, "details": details}, sort_keys=True))
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, exit_on_error="--json" not in sys.argv[1:])
    parser.add_argument("operation", choices=("write", "read"))
    parser.add_argument("path", type=Path)
    parser.add_argument("--json", action="store_true", help="Report the receipt operation as JSON")
    try:
        args = parser.parse_args()
    except argparse.ArgumentError:
        return diagnostic("arguments", 2, error="invalid arguments")
    try:
        expected = identity()
        built = expected["run_attempt"]
        if args.operation == "write":
            expected["digest"] = digest(os.environ.get("CANDIDATE_DIGEST"))
            # Each run/attempt/service is emitted once, after all candidate gates.
            with args.path.open("x", encoding="utf-8") as stream:
                json.dump(expected, stream, sort_keys=True)
                stream.write("\n")
        else:
            value = read_receipt(args.path, expected)
            built = os.environ.get("CANDIDATE_BUILT_ATTEMPT") or built
            if not args.json:
                print(f"digest={value}")
        if args.json:
            return diagnostic(args.operation, 0, service=expected["service"], built_attempt=built)
        return 0
    except (ValueError, OSError, RecursionError) as error:
        if args.json:
            if isinstance(error, (json.JSONDecodeError, UnicodeError, RecursionError)):
                reason = "invalid receipt JSON"
            elif isinstance(error, OSError):
                reason = error.strerror or "receipt I/O failed"
            else:
                reason = str(error)
            return diagnostic(args.operation, 1, error=reason)
        raise SystemExit(f"candidate receipt refused: {error}") from error


if __name__ == "__main__":
    raise SystemExit(main())
