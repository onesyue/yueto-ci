"""Aggregate shard sessions and check the admission envelope."""
from __future__ import annotations

import json

from .collection import inspect_session, require_evidence_root, require_reference_join
from .config import SHA, SKIP_BASELINE
from .sharding import validate_plan
from .skip_baseline import skip_baseline
from .support import (
    ROOT,
    encoded,
    read_json,
    require,
    reference_role_for,
    role_order,
    runner_summary,
    sha,
    source_evidence,
    workflow_identity,
)


def _inspect_reference(value, reference, attempts):
    """A joined index is a summary. Rebuild it from the original collect-only receipts."""
    require_evidence_root(reference)
    joined_path = reference / "joined.json"
    if not joined_path.exists() and not joined_path.is_symlink():
        session = inspect_session(reference, value, None, execution_attempt=attempts.get("reference"))
        return session, [session["invocation_id"]]

    payload = read_json(joined_path)
    assignments = value["assignments"]
    require(isinstance(payload, dict) and payload.get("schema") == 1
            and payload.get("assignment_id") == "reference"
            and payload.get("parts") == [a["id"] for a in assignments],
            "reference parts differ from plan")
    root = reference / "parts"
    require(not root.is_symlink() and root.is_dir()
            and {p.name for p in root.iterdir()} == set(payload["parts"]),
            "missing or unexpected reference parts")
    parts = [
        inspect_session(root / a["id"], value, a | {"collect_only": True}, expected_empty=True,
                        execution_attempt=attempts.get(reference_role_for(value, a["id"]), attempts.get("reference")))
        for a in assignments
    ]
    joined = require_reference_join(parts, payload.get("nodeids"), payload.get("collection_skips"))
    first = parts[0]
    require(joined["nodeids"] and joined["nodeids"] == payload["nodeids"]
            and sha(json.dumps(joined, sort_keys=True).encode()) == payload.get("junit_sha256")
            and first["invocation_id"] == payload.get("invocation_id")
            and first["runner_context"] == payload.get("runner_context")
            and all(p["execution_context"] == payload.get("execution_context") for p in parts),
            "invalid reference join")
    return {
        "assignment_id": "reference", "invocation_id": first["invocation_id"],
        **joined, "runner_context": first["runner_context"],
        "execution_context": first["execution_context"],
        "nonpassing_outcomes": [], "junit_sha256": payload["junit_sha256"],
        "pytest_process_exit_code": 0, "empty_assigned_collection": False,
    }, [p["invocation_id"] for p in parts]


def _plan_summary(value, reference, shards):
    """Count selected cases, including serial and zero-case shards, after exact coverage."""
    joined = require_reference_join(shards, reference["nodeids"], reference["collection_skips"])
    total = len(joined["nodeids"])
    require(total > 0, "empty reference collection")
    counts = {s["assignment_id"]: len(s["nodeids"]) for s in shards}
    return {
        "schema": 1, "plan_sha256": value["plan_sha256"], "release_acceptance": False,
        "shard_counts": counts, "collected_count": len(reference["nodeids"]),
        "union_count": total, "coverage_complete": True,
        "imbalance_ratio": max(counts.values()) * len(counts) / total,
    }


def aggregate(value, reference, directories, *, execution_attempts=None):
    attempts = execution_attempts or {}
    value = validate_plan(value)
    expected, invocations = _inspect_reference(value, reference, attempts)
    assignments = {item["id"]: item for item in value["assignments"]}
    require(len(directories) == len(assignments), "missing or extra shard receipts")
    results, ids = [], set()
    selected_modules = {n.split("::", 1)[0] for n in expected["nodeids"]}
    for directory in directories:
        require_evidence_root(directory)
        selection = read_json(directory / "selection.json")
        role = selection.get("assignment_id") if isinstance(selection, dict) else None
        require(isinstance(role, str) and role in assignments and role not in ids,
                "unknown or duplicate shard")
        expected_empty = selected_modules.isdisjoint(assignments[role]["modules"])
        result = inspect_session(directory, value, assignments[role], expected_empty=expected_empty,
                                 execution_attempt=attempts.get(role))
        results.append(result)
        ids.add(role)
        invocations.append(result["invocation_id"])
    require(len(invocations) == len(set(invocations)), "reused invocation evidence")
    results.sort(key=lambda r: r["assignment_id"])
    summary = _plan_summary(value, expected, results)
    return {
        "schema": 1, "status": "ORDINARY_CORPUS_COMPLETE",
        "release_acceptance": False, "native_and_skip_policy_acceptance": "NOT_EVALUATED",
        "plan_sha256": value["plan_sha256"], "source_revision": value["source_revision"],
        "context": value["context"], "case_count": summary["union_count"],
        "plan_summary": summary,
        "modules_without_selected_cases": sorted(set(value["modules"]) - selected_modules),
        "reference": expected, "shards": results,
        "runner_observations": runner_summary(value["context"], {
            r["assignment_id"]: r["runner_context"] for r in [expected, *results]}),
        "resources": {"status": "UNKNOWN"},
    }


def envelope(value):
    expected = dict(value)
    digest = expected.pop("admission_sha256", None)
    require(value.get("schema") == 1 and digest == sha(encoded(expected)),
            "admission envelope digest differs")
    require(value.get("identity") == workflow_identity(), "stale workflow admission")
    require(value.get("mode") in ("none", "legacy", "sharded"), "unknown admission mode")
    matrix = value.get("validation_matrix")
    non_runtime_only = value.get("non_runtime_only") is True
    non_runtime_empty = (
        value.get("mode") == "none"
        and non_runtime_only
        and isinstance(value.get("source_revision"), str)
        and SHA.fullmatch(value["source_revision"]) is not None
    )
    require(isinstance(matrix, list) and (bool(matrix) or non_runtime_empty)
            and all(isinstance(m, dict) for m in matrix),
            "missing selected validators")
    ops = [m for m in matrix if m.get("validation") == "yueops"]
    if value["mode"] == "none":
        require(not ops and value.get("ops_plan") is None, "unexpected Ops selection")
        if non_runtime_only:
            require(isinstance(value.get("source_revision"), str)
                    and SHA.fullmatch(value["source_revision"]) is not None
                    and isinstance(value.get("board_revision"), str)
                    and SHA.fullmatch(value["board_revision"]) is not None,
                    "invalid non-runtime Ops admission")
            require(value.get("validation_only") is None or value.get("validation_only") is True,
                    "validation_only must be absent or true")
            if value.get("validation_only") is True:
                require(value.get("admission_rule") is None,
                        "validation-only does not carry a release admission rule")
            else:
                require(value.get("admission_rule") == "signed-default-branch",
                        "non-runtime release admission requires signed-default-branch")
        else:
            require(value.get("non_runtime_only") is None and value.get("source_revision") is None,
                    "unexpected non-runtime marker or source revision")
    else:
        require(value.get("non_runtime_only") is None, "unexpected non-runtime marker")
        require(all(m.get("ref") == value["source_revision"]
                    and m.get("repo") == "onesyue/yueops" for m in ops),
                "Ops matrix source differs")
        if value["mode"] == "legacy":
            require([m.get("ops_role") for m in ops] == ["legacy"]
                    and value.get("ops_plan") is None, "invalid legacy role selection")
        else:
            planned = validate_plan(value["ops_plan"])
            if "source_evidence" in value:
                bound = value["source_evidence"]
                require(bound.get("source_revision") == value["source_revision"]
                        and bound.get("status") == "BOUND_SOURCE_EVIDENCE"
                        and bound.get("admission") is False, "invalid source evidence binding")
                source_evidence.validate_baseline(bound, value.get("skip_module_blobs", {}))
                reviewed_runner = skip_baseline()["reviewed_hosted"]["runner"]
                require(all(planned["context"].get(k) == v
                            for k, v in reviewed_runner.items()),
                        "source evidence runner differs from reviewed hosted scope")
                require(value.get("skip_baseline_sha256") ==
                        bound["evidence"][source_evidence.BASELINE]["sha256"],
                        "source baseline digest differs")
            else:
                baseline = skip_baseline()
                require(value.get("skip_baseline_sha256") == sha((ROOT / SKIP_BASELINE).read_bytes())
                        and isinstance(value.get("skip_module_blobs"), dict),
                        "skip baseline or shared collection inputs differ")
                require(value.get("validation_only") is None or value.get("validation_only") is True,
                        "validation_only must be absent or true")
                if value.get("validation_only") is True:
                    require(value.get("admission_rule") is None,
                            "validation-only does not carry a release admission rule")
                elif value.get("admission_rule") == "signed-default-branch":
                    require(value.get("estate_successor_of") is None
                            and value.get("template_writer_retired_at") is None
                            and value.get("pin_is_ancestor") is not True,
                            "signed admission does not carry a seal marker")
                else:
                    require(False,
                            "shared-input seals are retired; admit a signed default-branch commit")
            require(planned["source_revision"] == value["source_revision"]
                    and planned["context"]["board_revision"] == value["board_revision"]
                    and all(planned["context"][k] == v for k, v in value["identity"].items()),
                    "ordinary plan identity differs")
            require([m.get("ops_role") for m in ops]
                    == role_order(planned),
                    "missing or unexpected selected Ops roles")
    return value
