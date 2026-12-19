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


def load_workflow(text):
    """Keep Actions scalars (including on, false and 01) verbatim in both checks."""
    active = set()
    parsed = {}

    def unpack(node):
        if node in active:
            raise ValueError("工作流含循环引用")
        if node in parsed:
            return parsed[node]
        active.add(node)
        if isinstance(node, yaml.MappingNode) and node.tag == "tag:yaml.org,2002:map":
            value = {}
            for key, child in node.value:
                name = unpack(key)
                if not isinstance(name, str) or not name or name == "<<" or name in value:
                    raise ValueError("工作流的键无效或重复")
                value[name] = unpack(child)
        elif isinstance(node, yaml.SequenceNode) and node.tag == "tag:yaml.org,2002:seq":
            value = [unpack(child) for child in node.value]
        elif isinstance(node, yaml.ScalarNode) and node.tag == "tag:yaml.org,2002:str":
            value = node.value
        else:
            raise ValueError("工作流含不支持的节点")
        active.remove(node)
        parsed[node] = value
        return value

    try:
        workflow = unpack(yaml.compose(text, Loader=yaml.BaseLoader))
    except yaml.YAMLError as exc:
        raise ValueError("无法解析工作流 YAML") from exc
    if not isinstance(workflow, dict) or not workflow:
        raise ValueError("工作流必须是非空映射")
    return workflow


def runs_tests_or_builds(step):
    if step.get("uses", "").startswith(BUILD_ACTION):
        return True
    lines = step.get("run", "").splitlines()
    commands = "\n".join("" if line.lstrip().startswith("#") else line for line in lines)
    return any(TEST_OR_BUILD.search(line) or EXECUTOR.search(line)
               for line in commands.replace("\\\n", "").splitlines())


def environment(item):
    env = item.get("env", {})
    if not isinstance(env, dict):
        raise ValueError("环境变量必须是映射")
    return env


def inspect_timeouts(workflow):
    errors = []
    buckets = Counter()
    checked = 0
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        raise ValueError("工作流缺少有效的任务映射")
    workflow_env = environment(workflow)
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            raise ValueError("任务必须是映射")
        job_env = environment(job)
        if "steps" not in job and isinstance(job.get("uses"), str):
            continue
        steps = job.get("steps")
        if not isinstance(steps, list):
            raise ValueError("任务缺少有效的步骤列表")
        for index, step in enumerate(steps, 1):
            if not isinstance(step, dict) or ("run" in step) == ("uses" in step):
                raise ValueError("步骤必须指定 run 或 uses")
            command = step.get("run", step.get("uses"))
            if not isinstance(command, str) or not command.strip():
                raise ValueError("步骤命令无效")
            step_env = environment(step)
            if not runs_tests_or_builds(step):
                continue
            checked += 1
            label = f"{job_name} / {step.get('name') or step.get('id') or index}"
            match = TIMEOUT.fullmatch(str(step.get("timeout-minutes", "")))
            if not match:
                buckets["timeout_reference"] += 1
                errors.append(f"{label}: timeout-minutes must reference a named step timeout")
                continue
            variable = match[1]
            values = [workflow_env.get(variable)]
            values.extend(env[variable] for env in (job_env, step_env) if variable in env)
            if any(not re.fullmatch(r"[1-9][0-9]*", str(value)) for value in values):
                buckets["timeout_value"] += 1
                errors.append(f"{label}: workflow env {variable} must be positive whole minutes")
    if not checked:
        buckets["no_steps"] += 1
        errors.append("no test or build steps found")
    return errors, checked, buckets


def timeout_errors(workflow):
    return inspect_timeouts(workflow)[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflow", nargs="?", type=Path, default=BUILD_WORKFLOW)
    parser.add_argument("--summary-json", action="store_true", help="离线输出步骤超时检查的分类统计")
    args = parser.parse_args()
    path = args.workflow
    try:
        if args.summary_json and path.is_dir():
            path = path / ".github/workflows/build.yml"
        workflow = load_workflow(path.read_text(encoding="utf-8"))
        errors, checked, buckets = inspect_timeouts(workflow)
        code = int(bool(errors))
    except (OSError, ValueError, RecursionError):
        errors = ["无法读取工作流或工作流格式无效"]
        checked, buckets, code = 0, {"input_error": 1}, 2
    if args.summary_json:
        print(json.dumps({"tool": "check_step_timeouts", "checked": checked,
                          "buckets": buckets, "exit_code": code}, sort_keys=True))
        return code
    for error in errors:
        print(error, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
