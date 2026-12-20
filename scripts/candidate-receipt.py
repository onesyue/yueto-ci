#!/usr/bin/env python3
"""Bind the verified candidate digest to one immutable workflow handoff."""

import argparse
import json
import os
import re
import stat
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import NoReturn

sys.path.insert(0, str(Path(__file__).resolve().parent))
from source_evidence import Rejected, decode_json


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


def identity() -> dict[str, str | int]:
    patterns = {
        "service": ("CANDIDATE_SERVICE", r"[a-z0-9][a-z0-9-]*"),
        "repository": ("CANDIDATE_REPOSITORY", r"onesyue/(?!\.{1,2}\Z)[A-Za-z0-9._-]+"),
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
    # Both are canonical positive decimal strings, including for long inputs.
    if not isinstance(current, str) or (len(built), built) > (len(current), current):
        raise ValueError("candidate built attempt is newer than this publish")
    if record.get("run_attempt") != built:
        raise ValueError("candidate receipt identity differs from admitted plan")
    admitted = dict(record)
    admitted["run_attempt"] = current
    return admitted


def read_receipt(path: Path, expected: dict) -> str:
    with open(path, "rb", opener=_open_handoff) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise Rejected("candidate receipt must be a regular file")
        record = decode_json(stream.read())
    if not isinstance(record, dict):
        raise Rejected("candidate receipt must be an object")
    for key in (*expected, "digest"):
        if key not in record:
            raise Rejected(f"missing candidate receipt field: {key}")
    # True and 1.0 compare equal to the integer schema version in Python.
    if type(record["schema"]) is not int or record["schema"] != expected["schema"]:
        raise Rejected("invalid candidate receipt schema")
    value = digest(record.pop("digest"))
    if admitted_record(record, expected) != expected:
        raise ValueError("candidate receipt identity differs from admitted plan")
    pinned = os.environ.get("CANDIDATE_DIGEST")
    if pinned is not None and value != digest(pinned):
        raise ValueError("candidate receipt digest differs from expected digest")
    return value


def process(args: argparse.Namespace) -> None:
    expected = identity()
    if args.operation == "write":
        expected["digest"] = digest(os.environ.get("CANDIDATE_DIGEST"))
        # Each run/attempt/service is emitted once, after all candidate gates.
        with open(args.path, "x", encoding="utf-8", opener=_open_handoff) as stream:
            json.dump(expected, stream, sort_keys=True)
            stream.write("\n")
    else:
        value = read_receipt(args.path, expected)
        if not args.json:
            print(f"digest={value}")


def main() -> int:
    json_mode = "--json" in sys.argv[1:]
    parser_type = _JsonParser if json_mode else argparse.ArgumentParser
    parser = parser_type(description=__doc__, add_help=not json_mode, allow_abbrev=False)
    parser.add_argument("operation", choices=("write", "read"))
    parser.add_argument("path", type=Path)
    parser.add_argument("--json", action="store_true",
                        help="perform the operation and report its result without the digest")
    args = parser.parse_args()
    try:
        process(args)
    except FileExistsError:
        message = "candidate receipt already exists"
    except (OSError, UnicodeError):
        message = "cannot access candidate receipt"
    except ValueError as error:
        message = str(error)
    else:
        if args.json:
            print(json.dumps({"ok": True, "checked": 1, "errors": [], "operation": args.operation}))
        return 0
    if args.json:
        print(json.dumps({"ok": False, "checked": 0, "errors": [message]}))
    else:
        print(f"candidate receipt refused: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
