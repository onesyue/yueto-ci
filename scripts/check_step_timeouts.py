#!/usr/bin/env python3
"""Report unbounded test and build steps, including the CI validation executors."""

import argparse
import json
import re
import sys
from collections import Counter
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


class WorkflowError(ValueError):
    """Invalid workflow input, with a message safe to print."""


class WorkflowLoader(yaml.SafeLoader):
    """Reject duplicate keys before one job or command can hide another."""

    def flatten_mapping(self, node):
        if not isinstance(node, yaml.MappingNode):
            raise yaml.YAMLError("expected a workflow mapping")
        seen = set()
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode) or not key.value.strip() or key.value in seen:
                raise yaml.YAMLError("invalid or duplicate workflow key")
            seen.add(key.value)
        super().flatten_mapping(node)

    def construct_mapping(self, node, deep=False):
        # Actions keys are strings. YAML 1.1 would collapse job names like on and yes.
        self.flatten_mapping(node)
        return {key.value: self.construct_object(value, deep=deep) for key, value in node.value}


def load_workflow(path):
    try:
        return yaml.load(path.read_text(encoding="utf-8"), Loader=WorkflowLoader)
    # Invalid explicit YAML tags can surface native scalar conversion errors.
    except (OSError, ValueError, yaml.YAMLError, LookupError, AttributeError, OverflowError, RecursionError) as error:
        raise WorkflowError("cannot read or parse YAML") from error


def runs_tests_or_builds(step):
    commands = "\n".join(line for line in step.get("run", "").splitlines()
                         if not line.lstrip().startswith("#"))
    return (step.get("uses", "").startswith(BUILD_ACTION)
            or TEST_OR_BUILD.search(commands) or EXECUTOR.search(commands))


def inspect_timeouts(workflow, *, summary=False):
    if not isinstance(workflow, dict) or not isinstance(workflow.get("jobs"), dict) or not workflow["jobs"]:
        raise WorkflowError("expected a nonempty jobs mapping")
    env = workflow.get("env", {})
    if not isinstance(env, dict):
        raise WorkflowError("expected an env mapping")
    errors = []
    buckets = Counter()
    checked = 0
    for job_name, job in workflow["jobs"].items():
        if not isinstance(job, dict):
            raise WorkflowError(f"{job_name}: expected a job mapping")
        if "steps" not in job and isinstance(job.get("uses"), str) and job["uses"].strip():
            continue  # Reusable workflow call.
        steps = job.get("steps")
        if not isinstance(steps, list) or not steps:
            raise WorkflowError(f"{job_name}: expected a nonempty steps list")
        for index, step in enumerate(steps, 1):
            if not isinstance(step, dict) or ("run" in step) == ("uses" in step):
                raise WorkflowError(f"{job_name} / step {index}: expected one run or uses")
            command = step.get("run", step.get("uses"))
            if not isinstance(command, str) or not command.strip():
                raise WorkflowError(f"{job_name} / step {index}: invalid command")
            if not runs_tests_or_builds(step):
                continue
            checked += 1
            # Do not copy arbitrary shell commands into saved diagnostics.
            name = f"step {index}" if summary else step.get("name") or step.get("id") or command
            label = f"{job_name} / {name}"
            match = TIMEOUT.fullmatch(str(step.get("timeout-minutes", "")))
            if not match:
                buckets["timeout_reference"] += 1
                errors.append(f"{label}: timeout-minutes must reference a named step timeout")
                continue
            variable = match[1]
            value = env.get(variable)
            if not re.fullmatch(r"[1-9][0-9]*", str(value)):
                buckets["timeout_value"] += 1
                errors.append(f"{label}: workflow env {variable} must be positive whole minutes")
    if not checked:
        buckets["no_steps"] += 1
        errors.append("no test or build steps found")
    return errors, checked, buckets


def timeout_errors(workflow):
    return inspect_timeouts(workflow)[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflow", nargs="?", type=Path, default=BUILD_WORKFLOW)
    parser.add_argument("--json", action="store_true", help="emit an offline summary by timeout failure category")
    args = parser.parse_args(argv)
    try:
        errors, checked, buckets = inspect_timeouts(load_workflow(args.workflow), summary=args.json)
        code = int(bool(errors))
    except WorkflowError as error:
        errors = [f"invalid workflow: {error}"]
        checked, buckets, code = 0, {"input_error": 1}, 2
    if args.json:
        print(json.dumps({"tool": "check_step_timeouts", "checked": checked, "buckets": buckets,
                          "errors": errors, "exit_code": code}, sort_keys=True))
    else:
        for error in errors:
            print(error, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
