#!/usr/bin/env python3
"""Bind the verified candidate digest to one immutable workflow handoff."""

import argparse
import json
import os
import re
from pathlib import Path


def identity(receipt: dict | None = None) -> dict[str, str | int]:
    """Validate the same identity fields offline and in the workflow."""
    patterns = {
        "service": ("CANDIDATE_SERVICE", r"[a-z0-9][a-z0-9-]*"),
        "repository": ("CANDIDATE_REPOSITORY", r"onesyue/(?!\.{1,2}$)[A-Za-z0-9._-]+"),
        "source_sha": ("CANDIDATE_SOURCE_SHA", r"[0-9a-f]{40}"),
        "workflow_sha": ("GITHUB_SHA", r"[0-9a-f]{40}"),
        "run_id": ("GITHUB_RUN_ID", r"[1-9][0-9]*"),
        "run_attempt": ("GITHUB_RUN_ATTEMPT", r"[1-9][0-9]*"),
    }
    record: dict[str, str | int] = {"schema": 1}
    for key, (variable, pattern) in patterns.items():
        value = os.environ.get(variable) if receipt is None else receipt.get(key)
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise ValueError(f"invalid candidate identity: {key}")
        record[key] = value
    record["image"] = f"ghcr.io/onesyue/{record['service']}"
    return record


def digest(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise ValueError("invalid immutable candidate digest")
    return value


def check_path(path: Path) -> None:
    if ".." in path.parts or path.is_symlink() or path.parent.is_symlink():
        raise ValueError("unsafe handoff path")
    if not path.is_absolute() and not path.resolve().is_relative_to(Path.cwd()):
        raise ValueError("relative handoff path escapes working directory")


def unique_object(pairs: list[tuple]) -> dict:
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate JSON field")
    return values


def load_json(path: Path) -> object:
    check_path(path)
    if not path.is_file():
        raise ValueError("expected a regular handoff file")
    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    except RecursionError as error:
        raise ValueError("handoff JSON nested too deeply") from error


def read_receipt(path: Path) -> dict:
    record = load_json(path)
    if not isinstance(record, dict) or type(record.get("schema")) is not int:
        raise ValueError("candidate receipt must be an object with an integer schema")
    expected = identity(record)
    expected["digest"] = digest(record.get("digest"))
    if record != expected:
        raise ValueError("invalid candidate receipt schema or identity")
    return record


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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("write", "read"))
    parser.add_argument("path", type=Path)
    parser.add_argument("--json", action="store_true", help="print the validated receipt as JSON")
    args = parser.parse_args()
    expected = identity()
    if args.operation == "write":
        check_path(args.path)
        expected["digest"] = digest(os.environ.get("CANDIDATE_DIGEST"))
        # Each run/attempt/service is emitted once, after all candidate gates.
        with args.path.open("x", encoding="utf-8") as stream:
            json.dump(expected, stream, sort_keys=True)
            stream.write("\n")
        record = expected
    else:
        record = read_receipt(args.path)
        actual = dict(record)
        actual.pop("digest")
        if admitted_record(actual, expected) != expected:
            raise ValueError("candidate receipt identity differs from admitted plan")
    if args.json:
        print(json.dumps(record, sort_keys=True))
    elif args.operation == "read":
        print(f"digest={record['digest']}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as error:
        raise SystemExit(f"candidate receipt refused: {error}") from error
