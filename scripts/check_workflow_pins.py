#!/usr/bin/env python3
"""Check action and reusable workflow pins and require strict artifact downloads."""

import json
import re
import sys
from pathlib import Path

import yaml
from lib.policy_cli import PolicyParser

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
PIN = re.compile(
    r"([A-Za-z0-9-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)@(?!0{40})[0-9a-f]{40}"
)


class WorkflowLoader(yaml.BaseLoader):
    """Preserve scalar spelling and reject ambiguous mappings before inspection."""

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value) or "<<" in mapping:
            raise yaml.YAMLError("duplicate or merged mapping")
        return mapping


def fields(value):
    if not isinstance(value, dict):
        raise yaml.YAMLError("expected a mapping")
    result = {key.lower(): item for key, item in value.items()}
    if len(result) != len(value):
        raise ValueError("ambiguous key")
    return result


def references(workflow):
    jobs = fields(workflow).get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        raise ValueError("expected jobs")
    for number, job in enumerate(jobs.values(), 1):
        job = fields(job)
        if "uses" in job:
            yield {"job": number}, job
            if "steps" not in job:
                continue
        steps = job.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValueError("expected steps")
        for index, step in enumerate(steps, 1):
            step = fields(step)
            if "uses" in step:
                yield {"job": number, "step": index}, step


def check(paths):
    checked = downloads = 0
    errors = []
    for number, path in enumerate(paths, 1):
        try:
            workflow = yaml.load(
                path.read_text(encoding="utf-8"), Loader=WorkflowLoader
            )
            for location, step in references(workflow):
                checked += 1
                where = {"workflow": number, **location}
                uses = step["uses"]
                match = PIN.fullmatch(uses) if isinstance(uses, str) else None
                if not match or {".", ".."}.intersection(match[1].split("/")):
                    errors.append({**where, "code": "invalid_action_pin"})
                elif match[1].lower() == "actions/download-artifact":
                    downloads += 1
                    if fields(step.get("with", {})).get("digest-mismatch") != "error":
                        errors.append({**where, "code": "digest_mismatch_must_fail"})
                    if step.get("continue-on-error", "false") != "false":
                        errors.append({**where, "code": "download_failure_ignored"})
        except (OSError, UnicodeError):
            errors.append({"workflow": number, "code": "unreadable_workflow"})
        except (yaml.YAMLError, RecursionError, ValueError):
            errors.append({"workflow": number, "code": "invalid_workflow"})
    if not checked and not errors:
        errors.append({"code": "no_action_references"})
    return {
        "ok": not errors,
        "checked": checked,
        "downloads": downloads,
        "errors": errors,
    }


def main():
    parser = PolicyParser(__doc__)
    parser.add_argument("workflows", nargs="*", type=Path)
    args = parser.parse_args()
    paths = args.workflows or sorted(
        [*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")]
    )
    report = check(paths)
    if args.json:
        print(json.dumps(report))
    else:
        for error in report["errors"]:
            location = (
                paths[error["workflow"] - 1].name
                if "workflow" in error
                else "workflows"
            )
            for key in ("job", "step"):
                if key in error:
                    location += f" / {key} {error[key]}"
            print(f"{location}: {error['code']}", file=sys.stderr)
    return int(not report["ok"])


if __name__ == "__main__":
    sys.exit(main())
