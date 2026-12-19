#!/usr/bin/env python3
"""Bind the verified candidate digest to one immutable workflow handoff.

Use explain PATH to compare with the admitted workflow environment, or
explain PATH --against REFERENCE to compare two local receipts without CI.
"""

import json
import os
import re
import sys
from pathlib import Path

from native_node_contract.diagnostics import Diagnostics, argument_parser
from native_node_contract.manifest import ManifestError, parse_manifest


def identity(reference: dict | None = None) -> dict[str, str | int]:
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
        value = os.environ.get(variable, "") if reference is None else reference.get(key)
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise ValueError(f"invalid candidate identity: {key}")
        record[key] = value
    record["image"] = f"ghcr.io/onesyue/{record['service']}"
    return record


def digest(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise ValueError("invalid immutable candidate digest")
    return value


def admitted_identity() -> dict:
    """A later publish attempt may read the receipt from the attempt that built it."""
    expected = identity()
    built = os.environ.get("CANDIDATE_BUILT_ATTEMPT", "")
    if built == "":
        return expected
    if re.fullmatch(r"[1-9][0-9]*", built) is None:
        raise ValueError("invalid candidate built attempt")
    current = expected["run_attempt"]
    if not isinstance(current, str) or int(built) > int(current):
        raise ValueError("candidate built attempt is newer than this publish")
    expected["run_attempt"] = built
    return expected


def read_record(path: Path) -> dict:
    record = parse_manifest(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ManifestError("candidate receipt must be an object")
    return record


def reference_identity(path: Path) -> dict:
    reference = read_record(path)
    expected = identity(reference)
    expected["digest"] = digest(reference.get("digest"))
    if type(reference.get("schema")) is not int or reference != expected:
        raise ValueError("invalid reference receipt")
    return expected


def inspect_receipt(path: Path, against: Path | None, check: Diagnostics) -> dict:
    expected = reference_identity(against) if against else admitted_identity()
    record = read_record(path)
    # An admitted plan binds the identity. Only a reference receipt also
    # supplies an independent expected digest.
    if against is not None:
        check.compare(record, expected)
    else:
        try:
            digest(record.get("digest"))
        except ValueError:
            check.add("digest", "invalid" if "digest" in record else "missing")
        check.compare({key: value for key, value in record.items() if key != "digest"}, expected)
    return record


def main() -> int:
    parser = argument_parser(description=__doc__)
    parser.add_argument("operation", choices=("write", "read", "explain"))
    parser.add_argument("path", type=Path)
    parser.add_argument("--json", action="store_true", help="print a diagnostic summary")
    parser.add_argument("--against", type=Path, help="reference receipt for offline explain only")
    args = parser.parse_args()
    check = Diagnostics(args.operation)
    try:
        if args.against and args.operation != "explain":
            raise ValueError("--against is only valid for explain")
        if args.operation == "write":
            record = identity()
            record["digest"] = digest(os.environ.get("CANDIDATE_DIGEST"))
            # Each run/attempt/service is emitted once, after all candidate gates.
            with args.path.open("x", encoding="utf-8") as stream:
                json.dump(record, stream, sort_keys=True)
                stream.write("\n")
        else:
            record = inspect_receipt(args.path, args.against, check)
            if args.operation == "read" and not args.json:
                if check.issues:
                    if check.issues[0]["field"] == "digest":
                        raise ValueError("invalid immutable candidate digest")
                    raise ValueError("candidate receipt identity differs from admitted plan")
                print(f"digest={record['digest']}")
        if not check.issues:
            check.summary = {key: record[key] for key in ("service", "run_id", "run_attempt")}
            if args.operation == "read":
                check.summary["digest"] = record["digest"]
    except (ValueError, OSError) as exc:
        if not args.json:
            print(f"candidate receipt refused: {exc}", file=sys.stderr)
            return 1
        check.add("$", type(exc).__name__ if isinstance(exc, OSError) else str(exc))
    return check.emit(args.json)


if __name__ == "__main__":
    raise SystemExit(main())
