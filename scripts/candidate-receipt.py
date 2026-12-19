#!/usr/bin/env python3
"""Bind the verified candidate digest to one immutable workflow handoff."""

import argparse
import json
import os
from pathlib import Path
import re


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


def unique_fields(pairs: list[tuple[str, object]]) -> dict:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("duplicate candidate receipt field")
    return record


def admitted_attempt(current: str | int) -> str | int:
    """A later publish attempt may read the receipt from the attempt that built it."""
    built = os.environ.get("CANDIDATE_BUILT_ATTEMPT", "")
    if built == "":
        return current
    if re.fullmatch(r"[1-9][0-9]*", built) is None:
        raise ValueError("invalid candidate built attempt")
    if not isinstance(current, str) or int(built) > int(current):
        raise ValueError("candidate built attempt is newer than this publish")
    return built


def process(args: argparse.Namespace) -> dict:
    expected = identity()
    if args.operation == "write":
        expected["digest"] = digest(os.environ.get("CANDIDATE_DIGEST"))
        # Each run/attempt/service is emitted once, after all candidate gates.
        with args.path.open("x", encoding="utf-8") as stream:
            json.dump(expected, stream, sort_keys=True)
            stream.write("\n")
        return expected

    record = json.loads(args.path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(record, dict):
        raise TypeError("candidate receipt must be an object")
    expected["digest"] = digest(record.get("digest"))
    expected["run_attempt"] = admitted_attempt(expected["run_attempt"])
    # Python considers True and 1.0 equal to 1, but the wire schema is an integer.
    invalid = sorted(key for key, value in expected.items()
                     if type(record.get(key)) is not type(value) or record.get(key) != value)
    if invalid or record.keys() != expected.keys():
        message = "candidate receipt identity differs from admitted plan"
        if args.json:
            detail = "missing or invalid " + ", ".join(invalid) if invalid else "extra fields"
            message += f" ({detail})"
        raise ValueError(message)
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("write", "read"))
    parser.add_argument("path", type=Path)
    parser.add_argument("--json", action="store_true",
                        help="Report offline verification as JSON (write still creates the receipt)")
    args = parser.parse_args()
    try:
        record = process(args)
    except (ValueError, TypeError, OSError, RecursionError) as error:
        if not args.json:
            raise SystemExit(f"candidate receipt refused: {error}") from error
        hint = "Check the admitted identity and restore the original schema 1 receipt from the build."
        if args.operation == "write":
            hint = "Check the candidate environment, immutable digest and unused output path."
        print(json.dumps({"ok": False, "error": str(error), "hint": hint}, sort_keys=True))
        raise SystemExit(1) from error
    if args.json:
        print(json.dumps({"ok": True, "operation": args.operation, "schema": record["schema"],
                          "service": record["service"], "run_id": record["run_id"],
                          "run_attempt": record["run_attempt"], "digest_valid": True,
                          "hint": "Keep the receipt with the attempt that built the candidate."},
                         sort_keys=True))
    elif args.operation == "read":
        print(f"digest={record['digest']}")


if __name__ == "__main__":
    main()
