#!/usr/bin/env python3
"""Report unbounded test and build steps, including the CI validation executors."""

import argparse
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


class WorkflowLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise ValueError("工作流包含重复字段")
        return mapping


def load_workflow(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("工作流必须是普通文件")
    try:
        workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=WorkflowLoader)
    # Explicit scalar tags can fail inside a constructor before PyYAML wraps the error.
    except (yaml.YAMLError, RecursionError, OverflowError, ValueError, LookupError, AttributeError, TypeError) as exc:
        raise ValueError("工作流格式无效或包含重复字段") from exc
    if not isinstance(workflow, dict) or not isinstance(workflow.get("jobs"), dict) or not workflow["jobs"]:
        raise ValueError("工作流缺少有效的 jobs 映射")
    return workflow


def runs_tests_or_builds(step):
    commands = "\n".join(line for line in step.get("run", "").splitlines()
                         if not line.lstrip().startswith("#"))
    return (step.get("uses", "").startswith(BUILD_ACTION)
            or TEST_OR_BUILD.search(commands) or EXECUTOR.search(commands))


def valid_env(env):
    return isinstance(env, dict) and all(isinstance(key, str) and key.strip() for key in env)


def workflow_steps(workflow):
    jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
    if not isinstance(jobs, dict) or not all(
            isinstance(k, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", k) for k in jobs):
        raise ValueError("工作流任务格式无效")
    if not valid_env(workflow.get("env", {})):
        raise ValueError("工作流环境变量格式无效")
    for job_name, job in sorted(jobs.items()):
        if not isinstance(job, dict) or not valid_env(job.get("env", {})):
            raise ValueError("任务或任务环境变量格式无效")
        if "steps" not in job and isinstance(job.get("uses"), str) and job["uses"].strip():
            continue
        steps = job.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValueError("任务缺少有效的步骤列表")
        for index, step in enumerate(steps, 1):
            if not isinstance(step, dict) or ("run" in step) == ("uses" in step):
                raise ValueError("步骤必须指定 run 或 uses 中的一项")
            command = step.get("run", step.get("uses"))
            if not isinstance(command, str) or not command.strip() or not valid_env(step.get("env", {})):
                raise ValueError("步骤命令或环境变量格式无效")
            yield job_name, job, index, step


def timeout_findings(workflow):
    """Keep stable reason codes separate from the legacy step labels."""
    errors = []
    checked = 0
    for job_name, job, index, step in workflow_steps(workflow):
        if not runs_tests_or_builds(step):
            continue
        checked += 1
        name = step.get("name") or step.get("id")
        if not isinstance(name, str) or not re.fullmatch(r"[\w ()-]+", name):
            name = f"步骤 {index}"
        label = f"{job_name} / {name}"
        timeout = step.get("timeout-minutes")
        match = isinstance(timeout, str) and TIMEOUT.fullmatch(timeout)
        if not match:
            errors.append(("timeout_reference", f"{label}: timeout-minutes must reference a named step timeout"))
            continue
        variable = match[1]
        values = [workflow.get("env", {}).get(variable)]
        for scope in (job, step):
            if variable in scope.get("env", {}):
                values.append(scope["env"][variable])
        if any(type(v) not in (int, str) or not re.fullmatch(r"[1-9][0-9]*", str(v)) for v in values):
            errors.append(("timeout_minutes", f"{label}: workflow env {variable} must be positive whole minutes"))
    if not checked:
        errors.append(("timeout_empty", "no test or build steps found"))
    return errors


def timeout_errors(workflow):
    return [message for _, message in timeout_findings(workflow)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflow", nargs="?", type=Path, default=BUILD_WORKFLOW)
    args = parser.parse_args()
    try:
        errors = timeout_errors(load_workflow(args.workflow))
    except (OSError, ValueError):
        print("无法读取工作流，或任务和步骤格式无效", file=sys.stderr)
        return 1
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
