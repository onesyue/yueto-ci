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
    commands = "\n".join(line for line in step.get("run", "").splitlines()
                         if not line.lstrip().startswith("#"))
    return (step.get("uses", "").startswith(BUILD_ACTION)
            or TEST_OR_BUILD.search(commands) or EXECUTOR.search(commands))


def positive_minutes(value):
    if type(value) is int:
        return value if value > 0 else None
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*", value):
        return None
    try:
        return int(value)
    except ValueError:  # Exceeds Python's integer string conversion limit.
        return None


def step_timeout_error(workflow, job, step):
    reference = step.get("timeout-minutes")
    match = TIMEOUT.fullmatch(reference) if isinstance(reference, str) else None
    if not match:
        return "timeout-minutes must reference a named step timeout"
    variable = match[1]
    job_minutes = positive_minutes(job.get("timeout-minutes"))
    if "timeout-minutes" in job and job_minutes is None:
        return "job timeout-minutes must be positive whole minutes"
    # Check every definition, but only the effective value runs against this job.
    effective_minutes = 0
    for scope, owner in (("workflow", workflow), ("job", job), ("step", step)):
        env = owner.get("env", {})
        if not isinstance(env, dict):
            return f"{scope} env must be a mapping"
        if scope != "workflow" and variable not in env:
            continue
        minutes = positive_minutes(env.get(variable))
        if minutes is None or minutes > 360:
            return f"{scope} env {variable} must be positive whole minutes (1-360)"
        effective_minutes = minutes
    if job_minutes is not None and effective_minutes >= job_minutes:
        return f"{variable} must be below job timeout-minutes ({job_minutes})"
    return None


def check_workflow(workflow, *, json_output=False):
    errors = []
    checked = 0
    if not isinstance(workflow, dict) or not isinstance(workflow.get("jobs"), dict):
        return 0, ["workflow jobs must be a mapping"]
    for job_name, job in workflow["jobs"].items():
        if not isinstance(job, dict) or not isinstance(job.get("steps", []), list):
            errors.append(f"{job_name}: expected a job with a list of steps")
            continue
        for index, step in enumerate(job.get("steps", []), 1):
            if not isinstance(step, dict) or any(
                not isinstance(step.get(key, ""), str) for key in ("run", "uses")
            ):
                errors.append(f"{job_name} / step {index}: invalid step")
                continue
            if not runs_tests_or_builds(step):
                continue
            checked += 1
            error = step_timeout_error(workflow, job, step)
            if error:
                fallback = (
                    f"step {index}"
                    if json_output
                    else step.get("run") or step.get("uses")
                )
                label = step.get("name") or step.get("id") or fallback
                errors.append(f"{job_name} / {label}: {error}")
    if not checked and not errors:
        errors.append("no test or build steps found")
    return checked, errors


def timeout_errors(workflow):
    return check_workflow(workflow)[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflow", nargs="?", type=Path, default=BUILD_WORKFLOW)
    parser.add_argument(
        "--json", action="store_true", help="print a JSON summary on stdout"
    )
    args = parser.parse_args()
    try:
        with args.workflow.open(encoding="utf-8") as source:
            # Preserve scalar spelling so YAML cannot turn 01 or +1 into a valid minute.
            workflow = yaml.load(source, Loader=yaml.BaseLoader)
        checked, errors = check_workflow(workflow, json_output=args.json)
    except (OSError, UnicodeError):
        checked, errors = 0, ["cannot read workflow"]
    except (yaml.YAMLError, RecursionError):
        checked, errors = 0, ["invalid workflow YAML"]
    if args.json:
        print(json.dumps({"ok": not errors, "checked": checked, "errors": errors}))
    else:
        for error in errors:
            print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
