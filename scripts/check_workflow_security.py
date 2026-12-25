#!/usr/bin/env python3
"""Static GitHub Actions workflow security gate for yueto-ci.

Enforces four supply-chain and CI injection invariants across all
``.github/workflows/*.yml`` files:
1. 100% full 40-lowercase-hex commit-SHA pinning on external ``uses:`` actions
   (zero mutable tags like ``@v4`` or ``@master``, and digest-pinned ``docker://``);
2. Zero untrusted GitHub context expression injections inside ``run:`` shell
   blocks (``github.event.issue.*``, ``github.event.pull_request.*``,
   ``github.event.comment.*``, ``github.event.review*``, ``github.event.discussion.*``,
   ``github.event.commits*``, ``github.event.head_commit.*``, ``github.head_ref``);
3. Explicit ``permissions:`` declaration on every workflow (least-privilege mapping,
   never missing, ``write-all``, or ``read-all``);
4. Explicit positive integer ``timeout-minutes`` (1..360) on every non-reusable job.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml
from lib.policy_cli import PolicyParser

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
JOB_ALLOWANCE = 360
POSITIVE_INT = re.compile(r"^[1-9][0-9]*$")
EXTERNAL_SHA_PIN = re.compile(
    r"^([A-Za-z0-9-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)@(?!0{40})([0-9a-f]{40})$"
)
DOCKER_DIGEST_PIN = re.compile(r"^docker://[^\s@]+@sha256:(?!0{64})[0-9a-f]{64}$")
LOCAL_REUSABLE_WORKFLOW = re.compile(r"^\./\.github/workflows/([A-Za-z0-9_.-]+\.ya?ml)$")
EXPRESSION_BLOCK = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
SINGLE_QUOTED_STRING = re.compile(r"'(?:[^']|'')*'")
BRACKET_STR_INDEX = re.compile(r"""\[\s*(?:'([^']+)'|"([^"]+)")\s*\]""")
BRACKET_NUM_INDEX = re.compile(r"\[\s*(?:\d+|\*)\s*\]")
UNTRUSTED_GITHUB_CONTEXT = re.compile(
    r"(?<![A-Za-z0-9_.$])github\s*\.\s*(?:"
    r"head_ref\b|"
    r"event\s*\.\s*(?:"
    r"issue\b|"
    r"pull_request\b|"
    r"comment\b|"
    r"review\b|"
    r"review_comment\b|"
    r"discussion\b|"
    r"discussion_comment\b|"
    r"pages\b|"
    r"commits\b|"
    r"head_commit\b"
    r")"
    r")",
    re.IGNORECASE,
)
ALLOWED_PERMISSION_SCOPES = frozenset({
    "actions",
    "attestations",
    "checks",
    "contents",
    "deployments",
    "discussions",
    "id-token",
    "issues",
    "models",
    "packages",
    "pages",
    "pull-requests",
    "repository-projects",
    "security-events",
    "statuses",
})
ALLOWED_PERMISSION_LEVELS = frozenset({"read", "write", "none"})


class _WorkflowAstLoader(yaml.BaseLoader):
    """Preserve raw scalar styles and reject duplicate or merged YAML keys."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value) or "<<" in mapping:
            raise yaml.YAMLError("duplicate or merged YAML mapping")
        return mapping


def _mapping_nodes(node: yaml.Node) -> dict[str, yaml.Node]:
    if not isinstance(node, yaml.MappingNode):
        raise ValueError("expected YAML mapping")
    result: dict[str, yaml.Node] = {}
    seen_lower: set[str] = set()
    for key_node, val_node in node.value:
        if not isinstance(key_node, yaml.ScalarNode):
            raise ValueError("non-scalar YAML key")
        key = key_node.value
        lowered = key.lower()
        if key == "<<" or lowered in seen_lower:
            raise ValueError("duplicate or ambiguous YAML key")
        seen_lower.add(lowered)
        result[lowered] = val_node
    return result


def _unquoted_positive_minutes(node: yaml.Node) -> int | None:
    if not isinstance(node, yaml.ScalarNode):
        return None
    if node.style not in (None, ""):
        return None
    if POSITIVE_INT.fullmatch(node.value) is None:
        return None
    minutes = int(node.value)
    if not 1 <= minutes <= JOB_ALLOWANCE:
        return None
    return minutes


def _validate_permissions_node(node: yaml.Node | None) -> str | None:
    if node is None:
        return "missing_permissions"
    if not isinstance(node, yaml.MappingNode):
        return "invalid_permissions"
    try:
        mapping = _mapping_nodes(node)
    except ValueError:
        return "invalid_permissions"
    for scope, level_node in mapping.items():
        if scope not in ALLOWED_PERMISSION_SCOPES:
            return "invalid_permissions"
        if not isinstance(level_node, yaml.ScalarNode):
            return "invalid_permissions"
        if level_node.value not in ALLOWED_PERMISSION_LEVELS:
            return "invalid_permissions"
    return None


def _normalize_expression(expr: str) -> str:
    normalized = expr
    while True:
        updated = BRACKET_STR_INDEX.sub(
            lambda m: "." + (m.group(1) if m.group(1) is not None else m.group(2)),
            normalized,
        )
        updated = BRACKET_NUM_INDEX.sub("[*]", updated)
        if updated == normalized:
            break
        normalized = updated
    return SINGLE_QUOTED_STRING.sub("''", normalized)


def _has_untrusted_run_expression(run_script: str) -> bool:
    for raw_expr in EXPRESSION_BLOCK.findall(run_script):
        normalized = _normalize_expression(raw_expr)
        if UNTRUSTED_GITHUB_CONTEXT.search(normalized):
            return True
    return False


def _validate_uses_pin(uses_value: str, workflow_dir: Path, *, allow_local_workflow: bool) -> bool:
    if allow_local_workflow:
        local_match = LOCAL_REUSABLE_WORKFLOW.fullmatch(uses_value)
        if local_match is not None:
            target = workflow_dir / local_match.group(1)
            return target.is_file() and not target.is_symlink()
    if DOCKER_DIGEST_PIN.fullmatch(uses_value) is not None:
        return True
    ext_match = EXTERNAL_SHA_PIN.fullmatch(uses_value)
    if ext_match is None:
        return False
    segments = ext_match.group(1).split("/")
    return not {".", ".."}.intersection(segments)


def _check_step_node(
    step_node: yaml.Node,
    where: dict[str, int],
    workflow_dir: Path,
    errors: list[dict[str, Any]],
) -> int:
    try:
        step = _mapping_nodes(step_node)
    except ValueError:
        errors.append({**where, "code": "invalid_step"})
        return 0
    has_uses = "uses" in step
    has_run = "run" in step
    if has_uses == has_run:
        errors.append({**where, "code": "invalid_step"})
        return 0
    if has_uses:
        uses_node = step["uses"]
        if not isinstance(uses_node, yaml.ScalarNode) or not uses_node.value.strip():
            errors.append({**where, "code": "unpinned_action"})
            return 1
        if not _validate_uses_pin(uses_node.value, workflow_dir, allow_local_workflow=False):
            errors.append({**where, "code": "unpinned_action"})
        return 1
    run_node = step["run"]
    if not isinstance(run_node, yaml.ScalarNode) or not run_node.value.strip():
        errors.append({**where, "code": "invalid_step"})
        return 0
    if _has_untrusted_run_expression(run_node.value):
        errors.append({**where, "code": "untrusted_run_expression"})
    return 0


def _check_job_node(
    job_node: yaml.Node,
    where: dict[str, int],
    workflow_dir: Path,
    errors: list[dict[str, Any]],
) -> tuple[int, int]:
    try:
        job = _mapping_nodes(job_node)
    except ValueError:
        errors.append({**where, "code": "invalid_job"})
        return 0, 0
    if "permissions" in job:
        perm_err = _validate_permissions_node(job["permissions"])
        if perm_err is not None:
            errors.append({**where, "code": "invalid_job_permissions"})
    if "uses" in job:
        if "steps" in job or "timeout-minutes" in job:
            errors.append({**where, "code": "invalid_reusable_job"})
        uses_node = job["uses"]
        if not isinstance(uses_node, yaml.ScalarNode) or not _validate_uses_pin(
            uses_node.value, workflow_dir, allow_local_workflow=True
        ):
            errors.append({**where, "code": "unpinned_action"})
        return 1, 1

    tm_node = job.get("timeout-minutes")
    if tm_node is None:
        errors.append({**where, "code": "missing_job_timeout"})
    elif _unquoted_positive_minutes(tm_node) is None:
        errors.append({**where, "code": "invalid_job_timeout"})

    steps_node = job.get("steps")
    if not isinstance(steps_node, yaml.SequenceNode) or not steps_node.value:
        errors.append({**where, "code": "invalid_job_steps"})
        return 1, 0

    uses_count = 0
    for step_idx, step_node in enumerate(steps_node.value, 1):
        uses_count += _check_step_node(
            step_node,
            {**where, "step": step_idx},
            workflow_dir,
            errors,
        )
    return 1, uses_count


def check(paths: list[Path]) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    workflows_checked = 0
    jobs_checked = 0
    uses_checked = 0

    if not paths:
        return {
            "ok": False,
            "workflows": 0,
            "jobs": 0,
            "uses": 0,
            "errors": [{"code": "no_workflows"}],
        }

    for wf_idx, path in enumerate(paths, 1):
        where_wf = {"workflow": wf_idx}
        try:
            if path.is_symlink() or not path.is_file():
                errors.append({**where_wf, "code": "unreadable_workflow"})
                continue
            raw_text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            errors.append({**where_wf, "code": "unreadable_workflow"})
            continue
        try:
            root_node = yaml.compose(raw_text, Loader=_WorkflowAstLoader)
            if root_node is None:
                raise ValueError("empty YAML")
            # Validate full YAML construction (rejects duplicate/merge keys everywhere).
            yaml.load(raw_text, Loader=_WorkflowAstLoader)
            top = _mapping_nodes(root_node)
        except (yaml.YAMLError, RecursionError, ValueError):
            errors.append({**where_wf, "code": "invalid_workflow"})
            continue

        workflows_checked += 1
        perm_error = _validate_permissions_node(top.get("permissions"))
        if perm_error is not None:
            errors.append({**where_wf, "code": perm_error})

        jobs_node = top.get("jobs")
        if not isinstance(jobs_node, yaml.MappingNode) or not jobs_node.value:
            errors.append({**where_wf, "code": "missing_jobs"})
            continue
        try:
            jobs_map = _mapping_nodes(jobs_node)
        except ValueError:
            errors.append({**where_wf, "code": "invalid_workflow"})
            continue

        for job_idx, (_, job_node) in enumerate(jobs_map.items(), 1):
            j_count, u_count = _check_job_node(
                job_node,
                {**where_wf, "job": job_idx},
                path.parent,
                errors,
            )
            jobs_checked += j_count
            uses_checked += u_count

    if jobs_checked == 0 and not errors:
        errors.append({"code": "no_jobs"})

    return {
        "ok": not errors,
        "workflows": workflows_checked,
        "jobs": jobs_checked,
        "uses": uses_checked,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = PolicyParser(__doc__.splitlines()[0])
    parser.add_argument("workflows", nargs="*", type=Path)
    args = parser.parse_args(argv)
    paths = list(args.workflows) or sorted(
        [*WORKFLOWS_DIR.glob("*.yml"), *WORKFLOWS_DIR.glob("*.yaml")]
    )
    report = check(paths)
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        for err in report["errors"]:
            loc = (
                paths[err["workflow"] - 1].name
                if "workflow" in err and 0 < err["workflow"] <= len(paths)
                else "workflows"
            )
            for key in ("job", "step"):
                if key in err:
                    loc += f" / {key} {err[key]}"
            print(f"{loc}: {err['code']}", file=sys.stderr)
    return int(not report["ok"])


if __name__ == "__main__":
    sys.exit(main())
