#!/usr/bin/env python3
"""Profile policy steps and parallel test modules, or summarize a saved JSONL run."""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def validate_options(parser, args):
    if args.top is None:
        args.top = 5
    if args.top <= 0:
        parser.error("--top must be positive")
    seconds = args.budget_seconds
    if seconds is not None and (not math.isfinite(seconds) or seconds < 0):
        parser.error("--budget-seconds must be finite and non-negative")


def save_records(path, records):
    try:
        with path.open("x", encoding="utf-8") as stream:
            for row in records:
                print(json.dumps(row, allow_nan=False), file=stream)
    except OSError as error:
        print(f"warning: could not save gate timings: {error}", file=sys.stderr)


def parse_record(line):
    row = json.loads(line.decode("utf-8"))
    if not isinstance(row, dict) or row.get("kind") not in ("step", "module"):
        return None
    name = row.get("name")
    seconds = row.get("duration_seconds")
    code = row.get("exit_code")
    if not isinstance(name, str) or not name.strip() or not name.isprintable():
        return None
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    if type(code) is not int or not -255 <= code <= 255:
        return None
    return {"kind": row["kind"], "name": name, "duration_seconds": seconds, "exit_code": code}


def read_records(path):
    records = []
    malformed = 0
    with path.open("rb") as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                row = parse_record(line)
            except (ValueError, RecursionError, OverflowError):
                row = None
            if row is None:
                malformed += 1
            else:
                records.append(row)
    return records, malformed


def report(args, records, malformed, code=None, elapsed=None):
    # Preserve gate order but remove worker completion order from the report.
    steps = [row for row in records if row["kind"] == "step"]
    modules = sorted((row for row in records if row["kind"] == "module"), key=lambda r: r["name"])
    ordered = steps + modules
    ranked = sorted(ordered, key=lambda r: (-r["duration_seconds"], r["name"], r["kind"]))
    budget = args.budget_seconds
    warnings = [r for r in ranked if budget is not None and r["duration_seconds"] > budget]
    if malformed:
        print(f"warning: skipped {malformed} malformed timing records", file=sys.stderr)
    for row in warnings:
        print(
            f"warning: {row['name']} took {row['duration_seconds']:.6g}s (budget {budget:g}s)",
            file=sys.stderr,
        )
    if args.json:
        print(
            json.dumps(
                {
                    "schema": 1,
                    "exit_code": code,
                    "elapsed_seconds": elapsed,
                    "records": ordered,
                    "malformed_records": malformed,
                    "slowest": ranked[: args.top],
                    "budget_seconds": budget,
                    "warnings": warnings,
                },
                allow_nan=False,
            )
        )
    else:
        print(f"Gate timing: {len(steps)} steps, {len(modules)} modules, {malformed} malformed")
        if elapsed is not None:
            print(f"Elapsed {elapsed:.3f}s exit={code}")
        for row in steps:
            print(f"  {row['name']} {row['duration_seconds']:.3f}s exit={row['exit_code']}")
        print("Slowest checks:")
        for row in ranked[: args.top]:
            print(
                f"  {row['duration_seconds']:.3f}s {row['kind']} {row['name']} exit={row['exit_code']}"
            )


def profile_gate(mode, module_file):
    # The shell is fail-fast. The next marker proves the preceding step
    # succeeded. Only the last step can carry the process failure.
    entry = Path(__file__).with_name("check-policy.sh")
    env = os.environ | {"_POLICY_MODULE_TIMINGS": str(module_file)}
    steps = []
    started = step_started = time.monotonic()
    with subprocess.Popen(["bash", str(entry), mode], env=env, stdout=subprocess.PIPE) as child:
        assert child.stdout is not None
        for line in child.stdout:
            now = time.monotonic()
            if steps:
                steps[-1]["duration_seconds"] = now - step_started
            step_started = now
            steps.append({"kind": "step", "name": line.decode().strip(), "exit_code": 0})
        status = child.wait()
        ended = time.monotonic()
    code = status if status >= 0 else 128 - status
    if steps:
        steps[-1].update(duration_seconds=ended - step_started, exit_code=code)
    try:
        modules, malformed = read_records(module_file) if module_file.exists() else ([], 0)
    except OSError as error:
        print(f"warning: could not read module timings: {error}", file=sys.stderr)
        modules, malformed = [], 0
    return steps + modules, malformed, code, ended - started


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(required=True, dest="command")
    run = commands.add_parser("run", help="Run the policy gate", allow_abbrev=False)
    run.add_argument("mode", choices=("quick", "ci"))
    run.add_argument("--profile", action="store_true", help="Display the timing report")
    run.add_argument("--timings", type=Path, help="Save timings to a new JSONL file")
    summary = commands.add_parser("summary", help="Read a saved run", allow_abbrev=False)
    summary.add_argument("file", type=Path)
    for command in (run, summary):
        command.add_argument("--json", action="store_true", help="Write one JSON object to stdout")
        command.add_argument("--top", type=int, help="Number of slowest checks to show (default 5)")
        command.add_argument(
            "--budget-seconds", type=float, help="Warn above this per-check duration"
        )
    args = parser.parse_args()
    validate_options(parser, args)
    if args.command == "summary":
        try:
            records, malformed = read_records(args.file)
        except OSError as error:
            parser.error(str(error))
        report(args, records, malformed)
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        records, malformed, code, elapsed = profile_gate(args.mode, Path(tmp) / "modules.jsonl")
    if args.timings:
        save_records(args.timings, records)
    report(args, records, malformed, code, elapsed)
    return code


if __name__ == "__main__":
    sys.exit(main())
