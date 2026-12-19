#!/usr/bin/env python3
"""Report unbounded test and build steps, including the CI validation executors."""

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

BUILD_WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/build.yml"
BUILD_ACTION = "docker/build-push-action@"
TEST_OR_BUILD = re.compile(
    r"\b(?:go\s+(?:test|build)|pytest(?=[\s;&|]|$)|unittest\s+discover|flutter\s+(?:test|build)"
    r"|node\s+--test|(?:npm|pnpm|yarn|bun|make|cargo|docker(?:\s+buildx)?)"
    r"\s+(?:run\s+)?(?:test|build)(?:[:.-][\w.-]+)?|playwright\s+test)\b"
)
EXECUTOR = re.compile(
    r"\b(?:board-validation(?:-output)?\.(?:sh|py)|node-validation\.sh"
    r"|ops-validation-(?:notices|selection|backend|obligations|frontend|miniapp|node)\.sh"
    r"|ops-service-owned\.sh|ui_static_units\.py[\"']?\s+validate|yueops-ci-toolchain-selfcheck)\b"
)
TIMEOUT = re.compile(r"\$\{\{\s*fromJSON\(env\.([A-Z][A-Z0-9_]*_STEP_TIMEOUT_MINUTES)\)\s*\}\}")


def runs_tests_or_builds(step):
    if not isinstance(step, dict):
        return False
    uses, run = step.get("uses"), step.get("run")
    if isinstance(uses, str) and uses.startswith(BUILD_ACTION):
        return True
    if not isinstance(run, str):
        return False
    commands = "\n".join(line for line in run.splitlines()
                         if not line.lstrip().startswith("#"))
    return bool(TEST_OR_BUILD.search(commands) or EXECUTOR.search(commands))


def positive_minutes(value, *, plain=False):
    if not re.fullmatch(r"[1-9][0-9]*", str(value)):
        return None
    if plain:
        # The original guard only checked the spelling, without integer conversion.
        return value
    try:
        return int(value)
    except ValueError:  # Exceeds Python's integer string conversion limit.
        return None


def step_budget(step, env, job_minutes, *, plain):
    match = TIMEOUT.fullmatch(str(step.get("timeout-minutes", "")))
    variable = match[1] if match else None
    minutes = positive_minutes(env.get(variable), plain=plain) if variable else None
    code, hint, error = "ok", "", ""
    if not match:
        error = "timeout-minutes must reference a named step timeout"
        code = "invalid_reference" if "timeout-minutes" in step else "missing_timeout"
        hint = ("Define TEST_STEP_TIMEOUT_MINUTES in workflow env and set timeout-minutes to "
                "${{ fromJSON(env.TEST_STEP_TIMEOUT_MINUTES) }}.")
    elif minutes is None:
        error = f"workflow env {variable} must be positive whole minutes"
        code = "invalid_minutes"
        hint = f"Set {variable} in workflow env to a whole number of minutes greater than zero."
    elif job_minutes is not None and minutes >= job_minutes:
        hint = "Reserve time for other steps by keeping this budget below the job timeout."
    return {"variable": variable, "minutes": minutes, "job_minutes": job_minutes,
            "code": code, "hint": hint}, error


def timeout_report(workflow, *, plain=False):
    jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
    env = workflow.get("env") if isinstance(workflow, dict) else None
    env = env if isinstance(env, dict) else {}
    errors = []
    hints = []
    rows = []
    skipped = 0
    jobs = jobs if isinstance(jobs, dict) else {}
    for job_name in jobs if plain else sorted(jobs, key=str):
        job = jobs[job_name]
        steps = job.get("steps") if isinstance(job, dict) else None
        if not isinstance(steps, list):
            continue
        job_minutes = None if plain else positive_minutes(job.get("timeout-minutes"))
        for index, step in enumerate(steps, 1):
            if not runs_tests_or_builds(step):
                skipped += 1
                continue
            # Keep the historical command fallback in text only.
            name = step.get("name") or step.get("id")
            if not name:
                name = (step.get("run") or step["uses"]) if plain else f"step {index}"
            budget, error = step_budget(step, env, job_minutes, plain=plain)
            if error:
                errors.append(f"{job_name} / {name}: {error}")
            rows.append({"job": str(job_name), "step": str(name), "index": index, **budget})
    if not rows:
        errors.append("no test or build steps found")
        hints.append("Check jobs.*.steps for a recognized test or build command or executor.")
    return {"checked": len(rows), "skipped": skipped, "steps": rows, "errors": errors, "hints": hints}


def timeout_errors(workflow):
    return timeout_report(workflow, plain=True)["errors"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflow", nargs="?", type=Path, default=BUILD_WORKFLOW)
    parser.add_argument("--json", action="store_true", help="report step budgets and repair hints as JSON")
    args = parser.parse_args()
    try:
        with args.workflow.open() as source:
            workflow = yaml.safe_load(source)
    except (OSError, ValueError, yaml.YAMLError):
        if not args.json:
            raise
        print(json.dumps({"errors": ["cannot read workflow"], "hints": ["Check the file path and YAML syntax."]}))
        return 1
    if args.json:
        report = timeout_report(workflow)
        print(json.dumps(report, sort_keys=True))
        return int(bool(report["errors"]))
    errors = timeout_errors(workflow)
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
