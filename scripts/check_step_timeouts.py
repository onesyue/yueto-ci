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
MAX_STEP_MINUTES = 360
TEST_OR_BUILD = re.compile(
    r"\bpython(?:[23](?:\.\d+)?)?[\"']?(?:[ \t]+-[a-zA-Z]+)*[ \t]+-m[ \t]+unittest(?=[\s;&|]|$)|"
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
SENSITIVE_LABEL = re.compile(
    r"bearer\b|basic\s|password|secret|token|(?:private|api)[ _-]?key|gh[pousr]_|github_pat_|[a-z0-9]{32,}",
    re.IGNORECASE,
)


class WorkflowLoader(yaml.BaseLoader):
    """Keep scalar spelling and reject keys that would silently replace a check."""

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise yaml.YAMLError("duplicate workflow key")
        return mapping


def runs_tests_or_builds(step):
    commands = "\n".join(line for line in step.get("run", "").splitlines()
                         if not line.lstrip().startswith("#"))
    commands = commands.replace("\\\n", "")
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
    if reference is None or reference == "":
        return "timeout-minutes 缺少具名步骤超时变量引用"
    match = TIMEOUT.fullmatch(reference) if isinstance(reference, str) else None
    if not match:
        if type(reference) is int or (isinstance(reference, str) and re.fullmatch(r"[+-]?[0-9]+", reference)):
            minutes = positive_minutes(reference)
            if minutes is None or minutes > MAX_STEP_MINUTES:
                return f"timeout-minutes 必须引用值为 1-{MAX_STEP_MINUTES} 的整数分钟变量"
        return "timeout-minutes must reference a named step timeout"
    variable = match[1]
    label = "步骤超时变量" if SENSITIVE_LABEL.search(variable) else variable
    job_minutes = positive_minutes(job.get("timeout-minutes"))
    if "timeout-minutes" in job and job_minutes is None:
        return "job timeout-minutes must be positive whole minutes"
    # Check every definition, but only the effective value runs against this job.
    effective_minutes = 0
    for scope, owner in (("workflow", workflow), ("job", job), ("step", step)):
        env = owner.get("env", {})
        if not isinstance(env, dict):
            return f"{scope} env must be a mapping"
        if variable not in env:
            if scope == "workflow":
                return f"workflow env 未定义 {label}"
            continue
        minutes = positive_minutes(env.get(variable))
        if minutes is None or minutes > MAX_STEP_MINUTES:
            return f"{scope} env {label} must be positive whole minutes (1-{MAX_STEP_MINUTES})"
        effective_minutes = minutes
    if job_minutes is not None and effective_minutes >= job_minutes:
        return f"{label} must be below job timeout-minutes ({job_minutes})"
    return None


def valid_step(step):
    if not isinstance(step, dict) or ("run" in step) == ("uses" in step):
        return False
    command = step.get("run", step.get("uses"))
    return (isinstance(command, str) and bool(command.strip())
            and all(isinstance(step.get(key, ""), str) for key in ("name", "id")))


def check_workflow(workflow, *, json_output=False):
    errors = []
    checked = 0
    if not isinstance(workflow, dict) or not isinstance(workflow.get("jobs"), dict):
        return 0, ["workflow jobs must be a mapping"]
    for number, (job_name, job) in enumerate(workflow["jobs"].items(), 1):
        if not isinstance(job_name, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]*", job_name):
            errors.append(f"job {number}: invalid job id")
            continue
        if SENSITIVE_LABEL.search(job_name):
            job_name = f"job {number}"
        if isinstance(job, dict) and "uses" in job:
            # A reusable workflow call has no local steps.
            if "steps" in job or not isinstance(job["uses"], str) or not job["uses"].strip():
                errors.append(f"{job_name}: invalid reusable workflow")
            continue
        if not isinstance(job, dict) or not isinstance(job.get("steps"), list) or not job["steps"]:
            errors.append(f"{job_name}: expected a job with a list of steps")
            continue
        for index, step in enumerate(job["steps"], 1):
            if not valid_step(step):
                errors.append(f"{job_name} / step {index}: invalid step")
                continue
            if not runs_tests_or_builds(step):
                continue
            checked += 1
            error = step_timeout_error(workflow, job, step)
            if error:
                # Commands and expressions can contain credentials.
                label = step.get("name") or step.get("id") or f"step {index}"
                if not re.fullmatch(r"[\w .(),&/-]{1,100}", label) or SENSITIVE_LABEL.search(label):
                    label = f"step {index}"
                errors.append(f"{job_name} / {label}: {error}")
    if not checked and not errors:
        errors.append("no test or build steps found")
    return checked, errors


def timeout_errors(workflow):
    return check_workflow(workflow)[1]


def main():
    as_json = "--json" in sys.argv[1:]
    parser = argparse.ArgumentParser(
        description=__doc__, add_help=not as_json, exit_on_error=not as_json, allow_abbrev=False,
    )
    parser.add_argument("workflow", nargs="?", type=Path, default=BUILD_WORKFLOW)
    parser.add_argument(
        "--json", action="store_true", help="以 JSON 格式输出检查结果"
    )
    try:
        args = parser.parse_args()
    except argparse.ArgumentError:
        print(json.dumps({"ok": False, "checked": 0, "errors": ["invalid command arguments"]}))
        return 2
    try:
        with args.workflow.open(encoding="utf-8") as source:
            # Preserve scalar spelling so YAML cannot turn 01 or +1 into a valid minute.
            workflow = yaml.load(source, Loader=WorkflowLoader)
        checked, errors = check_workflow(workflow, json_output=args.json)
    except (OSError, UnicodeError):
        checked, errors = 0, ["cannot read workflow"]
    except (yaml.YAMLError, RecursionError, ValueError, OverflowError):
        checked, errors = 0, ["invalid workflow YAML"]
    if args.json:
        print(json.dumps({"ok": not errors, "checked": checked, "errors": errors}))
    else:
        for error in errors:
            print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
