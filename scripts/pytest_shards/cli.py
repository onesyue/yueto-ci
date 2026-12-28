"""Plan Ops jobs, execute the source-owned selection and strictly join evidence.

The ordinary corpus verdict alone never supplies complete release acceptance.
"""
from __future__ import annotations

import argparse
import configparser
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from .collection import (
    collect_reference_parts,
    inspect_session,
    join_reference_collections,
    require_evidence_root,
    require_shard_indices,
    shard_pythonpath,
)
from .config import DIAGNOSTIC_OVERRIDES, NATIVE_TARGETS, SHA, SKIP_BASELINE
from .policy_history import skip_blob_precheck_command
from .reporting import aggregate, envelope
from .sharding import duration_balance, plan, validate_plan
from .skip_baseline import generate_skip_baseline
from .skip_bindings import admit_skips, load_ops_skip_evidence, prepare_skip_bindings
from .support import (
    ROOT,
    admit_signed_default_branch,
    git,
    read_json,
    require,
    retain_rejection,
    reference_batches,
    role_order,
    runner_context,
    runner_summary,
    safe_module,
    seal,
    serial_modules,
    sha,
    shared_inputs,
    source_evidence,
    tree_inputs,
    verify_source_evidence,
    workflow_identity,
)
from .timing import (
    detach_ordinary_weights,
    load_timing,
    previous_ordinary_weights_command,
    publish_ordinary_weights_command,
)
from .transitions_estate import generate_retired_host_baseline


def _expansion_inputs(targets, runner, capacity, shards, validation_only):
    require(isinstance(validation_only, bool), "validation_only must be boolean")
    require(type(capacity) is int and capacity > 0, "capacity must be positive")
    require(type(shards) is int and shards > 0, "invalid shard capacity")
    require(runner in ("ubuntu-24.04", "yue-local-release"), "unsupported runner")
    matrix = targets["validation_matrix"]
    non_runtime_empty = (
        targets.get("ops_non_runtime_only") is True
        and targets.get("matrix") == []
        and matrix == []
    )
    require(isinstance(matrix, list) and (bool(matrix) or non_runtime_empty)
            and all(isinstance(m, dict) for m in matrix),
            "empty or invalid validation matrix")
    selected = [m for m in matrix if m.get("validation") == "yueops"]
    require(len(selected) <= 1, "duplicate Ops validation records")
    return matrix, selected


def expand(targets, source, board, runner, capacity, shards, timing=None, weights=None, *,
           validation_only=False, ops_source=None):
    """Expand an exact target plan, without pytest collection or import."""
    matrix, selected = _expansion_inputs(targets, runner, capacity, shards, validation_only)
    value = {"schema": 1, "identity": workflow_identity(), "mode": "none",
             "source_revision": None, "board_revision": board,
             "ops_plan": None, "validation_matrix": matrix}
    used_weights = None
    if not selected and targets.get("ops_non_runtime_only") is True:
        ops_ref = ops_source or targets.get("ops_source_ref") or targets.get("ops_source")
        require(isinstance(ops_ref, str) and SHA.fullmatch(ops_ref),
                "Ops source must be resolved exactly")
        require(isinstance(board, str) and SHA.fullmatch(board),
                "invalid reviewed Board identity")
        require(not any(m.get("validation") == "yueops" for m in targets.get("matrix", [])),
                "Ops non-runtime plan cannot build Ops images")
        require(source is not None, "Ops source checkout missing")
        if validation_only:
            source_evidence.verify_signed_commit(source, ops_ref)
            value["validation_only"] = True
        else:
            admit_signed_default_branch(source, ops_ref)
            value["admission_rule"] = "signed-default-branch"
        value.update(mode="none", non_runtime_only=True, source_revision=ops_ref,
                     board_revision=board, ops_plan=None, validation_matrix=matrix)
    elif selected:
        ops = selected[0]
        require(ops.get("repo") == "onesyue/yueops" and SHA.fullmatch(ops.get("ref", "")),
                "Ops source must be resolved exactly")
        require(SHA.fullmatch(board), "invalid reviewed Board identity")
        require(all(m.get("ref") == ops["ref"] for m in targets["matrix"]
                    if m.get("validation") == "yueops"), "Ops image and validation differ")
        value["source_revision"] = ops["ref"]
        if runner == "yue-local-release":
            value["mode"] = "legacy"
            roles = ["legacy"]
        else:
            require(source is not None, "Ops source checkout missing")
            if validation_only:
                # Owner signature admits any branch. Promotion seals stay on the other path.
                source_evidence.verify_signed_commit(source, ops["ref"])
            context = value["identity"] | {
                "board_revision": board, "runner_os": os.environ.get("RUNNER_OS"),
                "runner_arch": os.environ.get("RUNNER_ARCH"),
                "runner_image": os.environ.get("ImageVersion"),
            }
            bound = None if validation_only else source_evidence.optional(source, ops["ref"])
            expected = plan(source, context, shards, serial_modules(source),
                            weights=weights, timing=timing)
            used_weights = detach_ordinary_weights(expected)
            require(expected["source_revision"] == ops["ref"], "planned source checkout differs")
            if validation_only:
                files = tree_inputs(source, ops["ref"])
                value["validation_only"] = True
                value.update(mode="sharded", ops_plan=expected,
                             common_inputs=shared_inputs(source, ops["ref"]),
                             skip_baseline_sha256=sha((ROOT / SKIP_BASELINE).read_bytes()),
                             skip_module_blobs={p: files[p][1] for p in expected["modules"]})
            elif bound is not None:
                files = tree_inputs(source, ops["ref"])
                blobs = {p: files[p][1] for p in expected["modules"]}
                source_evidence.validate_baseline(bound, blobs)
                value.update(mode="sharded", ops_plan=expected,
                             common_inputs=shared_inputs(source, ops["ref"]),
                             source_evidence=bound, skip_module_blobs=blobs,
                             skip_baseline_sha256=bound["evidence"][source_evidence.BASELINE]["sha256"])
            else:
                admit_signed_default_branch(source, ops["ref"])
                common = shared_inputs(source, ops["ref"])
                files = tree_inputs(source, ops["ref"])
                value.update(mode="sharded", ops_plan=expected, common_inputs=common,
                             admission_rule="signed-default-branch",
                             skip_baseline_sha256=sha((ROOT / SKIP_BASELINE).read_bytes()),
                             skip_module_blobs={p: files[p][1] for p in expected["modules"]})
            roles = role_order(expected)
        value["validation_matrix"] = [
            row for m in matrix
            for row in ([m | {"ops_role": role} for role in roles] if m is ops else [m])
        ]
        if value["mode"] == "sharded":
            # Put short admission owners ahead of long ordinary groups even
            # for an all-target dispatch. Other validators keep their order.
            priority = {"native": 0, "reference": 1, "serial": 2}
            value["validation_matrix"].sort(
                key=lambda row: priority.get(
                    row.get("ops_role"),
                    1 if isinstance(row.get("ops_role"), str)
                    and row["ops_role"].startswith("reference-")
                    else 4 if row.get("ops_role") else 3))
    value["max_parallel"] = max(1, min(capacity, len(value["validation_matrix"])))
    if runner == "yue-local-release":
        value["max_parallel"] = 1
    if value["mode"] != "none" and source is not None and isinstance(value.get("source_revision"), str):
        record = load_ops_skip_evidence(source, value["source_revision"])
        if record is not None:
            value["ops_skip_evidence"] = record
    if used_weights is not None:
        value["ordinary_weights"] = used_weights
    return seal(value, "admission_sha256")


def check_source(value, source, board):
    envelope(value)
    if value.get("validation_only") is True:
        source_evidence.verify_signed_commit(source, value["source_revision"])
    verify_source_evidence(value, source)
    if (value.get("mode") == "sharded"
            and value.get("admission_rule") == "signed-default-branch"):
        admit_signed_default_branch(source, value["source_revision"])
        require(shared_inputs(source, value["source_revision"]) == value.get("common_inputs"),
                "shared inputs differ from the signed commit")
    require(git(source, "rev-parse", "HEAD").decode().strip() == value["source_revision"]
            and not git(source, "status", "--porcelain", "--untracked-files=no"),
            "executing source differs or is dirty")
    require(git(board, "rev-parse", "HEAD").decode().strip() == value["board_revision"]
            and not git(board, "status", "--porcelain", "--untracked-files=no"),
            "executing Board fixture differs or is dirty")
    # The admitted contract is the tree bytes, not a second product tip. A
    # GitHub merge wrapper is authentic when a parent with the same tree is
    # owner-signed.
    source_evidence.verify_signed_tree(board, value["board_revision"])


def execute(value, source, board, role, output, site, *, diagnostics=None):
    """Run exactly one actual source entry; preserve failed and empty exits."""
    check_source(value, source, board)
    require(value["mode"] == "sharded", "selection is hosted-only")
    expected = validate_plan(value["ops_plan"])
    require_shard_indices(expected["assignments"])
    assignments = {a["id"]: a for a in expected["assignments"]}
    batches = dict(reference_batches(expected))
    require(role == "reference" or role in assignments or role in batches,
            "unknown execution role")
    current = plan(source, expected["context"],
                   sum(a["id"].startswith("ordinary-") for a in expected["assignments"]),
                   serial_modules(source),
                   weights=value.get("ordinary_weights"))
    detach_ordinary_weights(current)
    require(current == expected, "source collection inputs or assignments changed")
    actual_runner = runner_context(expected["context"], os.environ)
    require(os.environ.get("PYTEST_ADDOPTS", "") in ("", "--durations=25"),
            "unexpected pytest options")
    require(not os.environ.get("PYTEST_PLUGINS"), "unexpected pytest plugin override")
    timing = load_timing()
    if diagnostics is not None:
        diagnostics["artifacts"]["save"] = "incomplete"
    timing.install(output, site)
    if role == "reference" or role in batches:
        code = collect_reference_parts(
            expected, source, output, site, actual_runner, timing,
            only_ids=None if role == "reference" else batches[role],
            diagnostics=diagnostics)
        if diagnostics is not None:
            diagnostics["artifacts"]["save"] = "saved"
        return code
    modules = assignments[role]["modules"]
    selection = {
        "schema": 1, "plan_sha256": expected["plan_sha256"],
        "source_revision": expected["source_revision"], "entry_sha256": expected["entry_sha256"],
        "assignment_id": role, "modules": modules,
    }
    selection_path = output / "command.json"
    selection_path.write_text(json.dumps(selection) + "\n")
    metadata = read_json(output / "metadata.json")
    require(runner_context(expected["context"], metadata["identity"]) == actual_runner,
            "runner identity changed during preparation")
    env = os.environ | {"LENS_REPORT": str(output / "events.jsonl"),
                        "LENS_INVOCATION_ID": metadata["invocation_id"],
                        "PYTHONPATH": shard_pythonpath(source, site),
                        "YUEOPS_PYTEST_SERIAL": "1"}
    quarantine = source / "tests/quarantine.json"
    policy_quarantine = ROOT / "ci" / "quarantine.yaml"
    if (quarantine.is_symlink() or quarantine.exists()
            or os.environ.get("YUETO_SHARED_SELECTION", "[]") != "[]"
            or policy_quarantine.is_file()):
        env.update(PYTEST_PLUGINS="ops_quarantine", YUETO_OPS_TEST_SOURCE=str(source.resolve()),
                   YUETO_CI_QUARANTINE=str(policy_quarantine),
                   PYTHONPATH=str(ROOT / "scripts") + os.pathsep + env["PYTHONPATH"])
    (output / "pytest-start-unix-ns.txt").write_text(str(time.time_ns()))
    result = subprocess.run(
        ["bash", "scripts/run-pytest-parallel.sh", "--ci-selection", str(selection_path),
         "--selection-receipt", str(output / "selection.json")],
        cwd=source, env=env, check=False,
    )
    (output / "pytest-finish-unix-ns.txt").write_text(str(time.time_ns()))
    (output / "pytest-exit-code.txt").write_text(str(result.returncode))
    require(runner_context(expected["context"], os.environ) == actual_runner,
            "runner identity changed during execution")
    timing.summarize(output)
    if diagnostics is not None:
        diagnostics["artifacts"]["save"] = "saved"
        summary = read_json(output / "summary.json")
        if summary.get("evidence_status") == "COMPLETE" and len(summary["sessions"]) == 1:
            count = summary["sessions"][0]["corpus"]["count"]
            if type(count) is int and count >= 0:
                diagnostics["shard_counts"] = {role: count}
        diagnostics["pytest_exit_code"] = result.returncode
    if result.returncode == 5 and role != "reference":
        # A zero-case command is not passed; the independent reference must
        # still prove that its assigned modules were actually empty at join.
        inspect_session(output, expected, assignments[role], expected_empty=True,
                        execution_attempt=os.environ["GITHUB_RUN_ATTEMPT"])
        print("EMPTY_ASSIGNED_COLLECTION: exit 5 retained; reference join still required")
        return 0
    return result.returncode


def native_context(value, execution_attempt=None):
    context = {"schema": 1, "admission_sha256": value["admission_sha256"],
            "identity": value["identity"], "source_revision": value["source_revision"],
            "board_revision": value["board_revision"], "role": "native"}
    if execution_attempt and execution_attempt != value["identity"]["run_attempt"]:
        context["execution_attempt"] = execution_attempt
    return context


def native_execution_context(value, output, execution_attempt=None):
    result = read_json(output / "native-context.json")
    require(isinstance(result, dict), "invalid native context")
    observed = result.get("runner_context", {})
    require(isinstance(observed, dict)
            and set(observed) == {"runner_os", "runner_arch", "runner_image"},
            "missing native runner identity")
    validated = runner_context(value["ops_plan"]["context"], {
        "RUNNER_OS": observed["runner_os"], "RUNNER_ARCH": observed["runner_arch"],
        "ImageVersion": observed["runner_image"]})
    require(result == native_context(value, execution_attempt) | {"runner_context": validated},
            "native context differs")
    return result


def native_start(value, source, board, output):
    check_source(value, source, board)
    require(value["mode"] in ("sharded", "legacy"), "unexpected native start")
    observed = (runner_context(value["ops_plan"]["context"], os.environ)
                if value["mode"] == "sharded" else None)
    output.mkdir(parents=True, exist_ok=False)
    result = native_context(value, os.environ["GITHUB_RUN_ATTEMPT"])
    if observed is not None:
        result["runner_context"] = observed
    (output / "native-context.json").write_text(json.dumps(result) + "\n")
    return result


def native_receipts(value, output, execution_attempt=None):
    require(output.is_dir() and not output.is_symlink(), "invalid native evidence directory")
    context = native_execution_context(value, output, execution_attempt)
    expected_files = {"native-context.json", *[Path(t).stem + ".json" for t in NATIVE_TARGETS]}
    actual_files = {p.name for p in output.iterdir()}
    require(actual_files in (expected_files, expected_files | {"native.json"}),
            "missing or unexpected native receipt files")
    records, hashes = {}, {}
    for target, (floor, uid) in NATIVE_TARGETS.items():
        path = output / (Path(target).stem + ".json")
        require(path.is_file() and not path.is_symlink()
                and path.stat().st_size <= 1024 * 1024, "missing or unsafe native receipt")
        row = read_json(path)
        require(isinstance(row, dict), "invalid native receipt")
        required, passed = row.get("required"), row.get("passed")
        require(isinstance(required, list) and isinstance(passed, list)
                and all(isinstance(n, str) and n.startswith(target + "::") for n in required)
                and all(isinstance(n, str) for n in passed)
                and len(required) >= floor and len(required) == len(set(required))
                and passed == sorted(set(passed)) == sorted(required), "native required calls differ")
        require(row.get("binding") == context and row.get("target") == target
                and row.get("platform") == "linux" and type(row.get("uid")) is int
                and row["uid"] == uid and row.get("floor") == floor
                and row.get("collection_bad") is False and row.get("failed_or_skipped") == []
                and type(row.get("exitstatus")) is int and row["exitstatus"] == 0
                and type(row.get("process_exitstatus")) is int and row["process_exitstatus"] == 0,
                "native failed, incomplete or wrong context")
        records[target] = row
        hashes[path.name] = sha(path.read_bytes())
    return {"obligations": records, "receipt_sha256": hashes}


def native_terminal(value, source, board, output):
    check_source(value, source, board)
    require(value["mode"] == "sharded", "unexpected native terminal")
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    context = native_execution_context(value, output, attempt)
    require(context["runner_context"] == runner_context(value["ops_plan"]["context"], os.environ),
            "native runner identity changed during execution")
    result = context | {"status": "success"} | native_receipts(value, output, attempt)
    seal(result, "native_sha256")
    with (output / "native.json").open("x") as handle:
        handle.write(json.dumps(result) + "\n")
    return result


def export_source_baseline(source, revision):
    """Migrate approved records only. New observations never create approvals."""
    files = source_evidence.tree_inputs(source, revision)
    blobs = {path: row["git_blob"] for path, row in files.items() if safe_module(path)}
    value = {"source_revision": revision, "skip_module_blobs": blobs,
             "pin_is_ancestor": False}
    bound = prepare_skip_bindings(value, {}, require_native=False, check_shared_inputs=False)
    baseline = bound["baseline"]
    candidates = {}
    for name in ("successors", "relay_successors", "metrics_successors", "meter_successors",
                 "preservation_successors", "case_successors", "blob_successors",
                 "release_blob_successors", "i10_blob_successors", "ordinary_skips"):
        for nodeid, case in bound[name].items():
            candidates.setdefault(nodeid, []).append(case)
    for nodeid, case in baseline["cases"].items():
        candidates.setdefault(nodeid, []).append(case)
    hosted = bound["reviewed"].get("cases", {})
    mandatory_nodes = set()
    records, unmatched = {}, []
    for nodeid in sorted(candidates.keys() | hosted.keys()):
        module = nodeid.split("::", 1)[0]
        live = blobs.get(module)
        variants = []
        specific = hosted.get(nodeid)
        if specific is not None:
            if specific["module_blob"] == live:
                for variant in specific["variants"]:
                    case = {key: specific[key] for key in ("outcome", "module_blob", "disposition")}
                    if "native_target" in specific:
                        case["native_target"] = specific["native_target"]
                    variants.append(case | variant)
        else:
            for case in candidates.get(nodeid, []):
                if case["module_blob"] == live:
                    # Historical non-hosted records did not constrain pytest phase.
                    # Enumerate that existing allowance, never infer a new reason/blob.
                    for phase in ("setup", "call", "teardown"):
                        variants.append(case | {"when": phase, "disposition": "HISTORICAL_UNEXECUTED"})
        if variants:
            if module in NATIVE_TARGETS or nodeid in mandatory_nodes:
                # This tightens a historical label to an already mandatory
                # public same-run obligation. It does not manufacture a pass.
                for case in variants:
                    case.update(disposition="SAME_RUN_NATIVE_REQUIRED", native_target=module)
            records[nodeid] = list({source_evidence.canonical(row): row for row in variants}.values())
        else:
            unmatched.append(nodeid)
    collection = {}
    for module, case in baseline["collection_skips"].items():
        if case["module_blob"] == blobs.get(module):
            collection[module] = case
        else:
            unmatched.append(module)
    inputs = {path: row for path, row in files.items() if path not in source_evidence.EVIDENCE_PATHS}
    digest = source_evidence.digest(source_evidence.canonical(inputs))
    exported = {"schema": 1, "status": "HISTORICAL_SKIPS_NOT_PASSES", "inputs_sha256": digest,
                "context": baseline["context"], "cases": records, "collection_skips": collection}
    source_evidence.validate_baseline({"baseline": exported}, blobs)
    return {"schema": 1, "status": "EXPORT_WITH_UNMATCHED_HISTORY" if unmatched else "EXPORT_READY",
            "source_revision": revision, "public_policy_revision":
            git(ROOT, "rev-parse", "HEAD").decode().strip(),
            "authority_baseline_sha256": sha((ROOT / SKIP_BASELINE).read_bytes()),
            "unmatched": unmatched, "baseline": exported,
            "shared_inputs": {"schema": 1, "inputs": inputs, "inputs_sha256": digest},
            "admission": False}


def materialize_split_reference(directories, assignments, dest, *, bindings=None):
    """Union reference batch parts into the single tree aggregate reads."""
    from .artifacts import load_artifact

    dest.mkdir()
    (dest / "parts").mkdir()
    payloads = []
    records_by_id = {}
    invocation_by_id = {}
    for role, group in reference_batches({"assignments": assignments}):
        src = directories[role]
        require_evidence_root(src)
        for assignment_id in group:
            part = src / "parts" / assignment_id
            require(not part.parent.is_symlink() and not part.is_symlink(),
                    "symlink reference part")
        payload = load_artifact(src / "joined.json")
        records = payload.get("part_records")
        require(payload.get("parts") == list(group)
                and isinstance(records, list)
                and all(isinstance(item, dict) for item in records)
                and [item.get("assignment_id") for item in records] == list(group),
                "reference part does not match its assignment")
        for assignment_id, record in zip(group, records):
            part = src / "parts" / assignment_id
            metadata = read_json(part / "metadata.json")
            invocation_by_id[assignment_id] = metadata["invocation_id"]
            if assignment_id == group[0]:
                require(metadata["invocation_id"] == payload["invocation_id"],
                        "reused reference invocation")
            if bindings is not None:
                require(metadata["identity"]["GITHUB_RUN_ATTEMPT"] == bindings[role]["attempt"]
                        and metadata["identity"]["GITHUB_RUN_ID"] == os.environ["GITHUB_RUN_ID"]
                        and metadata["identity"]["GITHUB_SHA"] == os.environ["GITHUB_SHA"],
                        "reference execution identity differs")
            require(assignment_id not in records_by_id,
                    "reference part does not match its assignment")
            records_by_id[assignment_id] = {
                "assignment_id": assignment_id,
                "nodeids": record.get("nodeids"),
                "collection_skips": record.get("collection_skips"),
            }
            shutil.copytree(part, dest / "parts" / assignment_id, symlinks=True)
        payloads.append(payload)
    require(payloads and len(invocation_by_id) == len(set(invocation_by_id.values())),
            "reused reference invocation")
    require(all(item.get("execution_context") == payloads[0]["execution_context"]
                and item.get("runner_context") == payloads[0]["runner_context"]
                for item in payloads),
            "reference part execution context differs")
    ordered = [records_by_id[item["id"]] for item in assignments]
    joined = join_reference_collections(ordered)
    body = {
        "schema": 1, "assignment_id": "reference",
        "invocation_id": invocation_by_id[assignments[0]["id"]],
        "nodeids": joined["nodeids"],
        "collection_skips": joined["collection_skips"],
        "runner_context": payloads[0]["runner_context"],
        "execution_context": payloads[0]["execution_context"],
        "junit_sha256": sha(json.dumps(joined, sort_keys=True).encode()),
        "parts": [item["id"] for item in assignments],
    }
    (dest / "joined.json").write_text(json.dumps(body) + "\n")
    return dest


def join(value, evidence, validation_result, expected_sha, source=None, role_artifacts=None):
    envelope(value)
    if value.get("validation_only") is True:
        require(source is not None, "validation_only join requires the source checkout")
        source_evidence.verify_signed_commit(source, value["source_revision"])
    verify_source_evidence(value, source)
    if (value.get("mode") in ("sharded", "none")
            and value.get("admission_rule") == "signed-default-branch"):
        require(source is not None, "source checkout required")
        admit_signed_default_branch(source, value["source_revision"])
    require(value["admission_sha256"] == expected_sha, "plan job admission digest differs")
    if (value.get("mode") == "none"
            and value.get("non_runtime_only") is True
            and value.get("validation_matrix") == []):
        require(validation_result in ("skipped", "success"),
                "selected validation matrix did not succeed")
        return {"schema": 1, "status": "COMPLETE", "mode": "none",
                "non_runtime_only": True,
                "release_acceptance": not bool(value.get("validation_only", False)),
                "admission_sha256": value["admission_sha256"],
                "sharded_corpus_evaluated": False}
    if validation_result != "success":
        failed_roles = sorted(
            role
            for role, row in (role_artifacts or {}).items()
            if isinstance(row, dict)
            and row.get("job_conclusion") not in (None, "success")
        )
        detail = (
            " ("
            + ", ".join(
                f"{role}={role_artifacts[role].get('job_conclusion')}"
                for role in failed_roles
            )
            + ")"
            if failed_roles
            else ""
        )
        require(False, "selected validation matrix did not succeed" + detail)
    if value["mode"] != "sharded":
        return {"schema": 1, "status": "VALIDATION_MATRIX_COMPLETE",
                "mode": value["mode"], "admission_sha256": value["admission_sha256"],
                "sharded_corpus_evaluated": False}
    expected = validate_plan(value["ops_plan"])
    require_shard_indices(expected["assignments"])
    identity = value["identity"]
    assignment_ids = [a["id"] for a in expected["assignments"]]
    require(evidence.is_dir() and not evidence.is_symlink(), "missing evidence directory")
    prefix = f"ops-shard-{identity['run_id']}-{identity['run_attempt']}-"
    names = {p.name for p in evidence.iterdir()}
    if role_artifacts is None:
        require(all(name.startswith(prefix) for name in names), "unexpected evidence attempt")
        directories = {name[len(prefix):]: evidence / name for name in names}
        attempts = {}
    else:
        roles = {row["ops_role"] for row in value["validation_matrix"] if row["validation"] == "yueops"}
        require(set(role_artifacts) == roles, "job artifact roles differ from the signed plan")
        attempts = {role: row["attempt"] for role, row in role_artifacts.items()}
        directories = {}
        for role, binding in role_artifacts.items():
            attempt = attempts[role]
            require(isinstance(attempt, str) and re.fullmatch(r"[1-9][0-9]*", attempt) and
                    int(identity["run_attempt"]) <= int(attempt) <= int(os.environ["GITHUB_RUN_ATTEMPT"]),
                    "role execution attempt outside the admitted run")
            name = f"ops-shard-{identity['run_id']}-{attempt}-{role}"
            require(binding["artifact_name"] == name, "role artifact name differs")
            directories[role] = evidence / name
        require(names == {d.name for d in directories.values()}, "missing or unexpected evidence roles")
    legacy = {"reference", *assignment_ids, "native"}
    split = {*(role for role, _group in reference_batches(expected)), *assignment_ids, "native"}
    require(set(directories) in (legacy, split), "missing or unexpected evidence roles")
    native_directory = directories["native"]
    native = read_json(native_directory / "native.json")
    native_attempt = attempts.get("native")
    expected_native = (native_execution_context(value, native_directory, native_attempt)
                       | {"status": "success"} | native_receipts(value, native_directory, native_attempt))
    seal(expected_native, "native_sha256")
    require(native == expected_native, "native/source gate receipt differs")
    shard_dirs = [directories[role] for role in assignment_ids]
    if set(directories) == legacy:
        result = aggregate(expected, directories["reference"], shard_dirs, execution_attempts=attempts)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            reference = materialize_split_reference(
                directories, expected["assignments"], Path(tmp) / "reference", bindings=role_artifacts)
            result = aggregate(expected, reference, shard_dirs, execution_attempts=attempts)
    runners = {r["assignment_id"]: r["runner_context"]
               for r in [result["reference"], *result["shards"]]}
    runners["native"] = native["runner_context"]
    return {"schema": 1, "status": "VALIDATION_MATRIX_COMPLETE", "mode": "sharded",
            "admission_sha256": value["admission_sha256"], "ordinary": result,
            **({"role_artifacts": role_artifacts} if role_artifacts is not None else {}),
            "skip_admission": admit_skips(value, result, native, source),
            "runner_observations": runner_summary(expected["context"], runners),
            "native_and_source_gates": native, "host_linux_skip_policy": "ROOT_GATE_UNCHANGED"}


def admitted_board_revision(value, expect_sha256):
    """The Board commit a sealed Ops admission names, or a ValueError.

    The admission is the signed plan: `envelope` re-derives its digest and
    identity, and the digest must equal the one the plan job published, so a
    swapped or stale artifact cannot choose the Board a test job executes.
    """
    envelope(value)
    require(isinstance(expect_sha256, str) and len(expect_sha256) == 64
            and value.get("admission_sha256") == expect_sha256,
            "admission digest differs from the plan job")
    require(value.get("mode") in ("legacy", "sharded"), "admission selects no Ops validation")
    board = value.get("board_revision")
    require(isinstance(board, str) and SHA.fullmatch(board), "admission names no exact Board commit")
    return board


def board_revision_command(args):
    try:
        print(admitted_board_revision(read_json(args.admission), args.expect_sha256))
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(json.dumps({"status": "REJECTED", "release_acceptance": False,
                          "problem": str(error)}), file=sys.stderr)
        return 1
    return 0


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        if "--diagnostics-json" in sys.argv[1:] or (
                sys.argv[1:2] == ["balance"] and "--json" in sys.argv[2:]):
            print(json.dumps({"schema": 1, "status": "INVALID_ARGUMENTS",
                              "exit_code": 2, "release_acceptance": False}))
            self.exit(2)
        super().error(message)


def _parse_args():
    parser = _Parser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("plan")
    create.add_argument("--source", type=Path, required=True)
    create.add_argument("--context", type=Path, required=True)
    create.add_argument("--shards", type=int, required=True)
    create.add_argument("--serial-module", action="append", default=[])
    balance = sub.add_parser(
        "balance", help="用历史耗时检查普通分片并建议分配方案。",
        description="按模块预估普通分片负载，保留串行分片。缺测模块使用已知耗时的下中位数。")
    balance.add_argument("--plan", type=Path, required=True, help="plan 输出的模块计划")
    history = balance.add_mutually_exclusive_group(required=True)
    history.add_argument("--weights", type=Path, help="模块到正整数毫秒数的 JSON 对象")
    history.add_argument("--timing", type=Path, help="events.jsonl 或其所在目录")
    balance.add_argument("--max-skew", type=float, default=1.25,
                         help="最长耗时与平均耗时之比超过此值即为失衡（默认 1.25，最小 1）")
    balance.add_argument("--json", action="store_true", help="输出包含模块分配的单行 JSON")
    check = sub.add_parser(
        "verify-plan", help="核对收集清单与每个分片的执行证据，输出覆盖统计。",
        description="每个分片传一次 --shard。失衡比为最大用例数除以平均用例数，含串行和空分片。")
    aggregate_cli = sub.add_parser("aggregate")
    for verify in (aggregate_cli, check):
        verify.add_argument("--plan", type=Path, required=True)
        verify.add_argument("--reference", type=Path, required=True)
        verify.add_argument("--shard", type=Path, action="append", required=True)
    expand_cli = sub.add_parser("expand")
    expand_cli.add_argument("--targets", type=Path, required=True)
    expand_cli.add_argument("--source", type=Path)
    expand_cli.add_argument("--board", required=True)
    expand_cli.add_argument("--runner", required=True)
    expand_cli.add_argument("--capacity", type=int, required=True)
    expand_cli.add_argument("--shards", type=int, required=True)
    expand_cli.add_argument("--validation-only", action="store_true")
    expand_cli.add_argument("--ops-source")
    for command in (create, expand_cli):
        command.add_argument("--timing", type=Path, help="计时文件 events.jsonl 或其所在目录。")
        command.add_argument("--weights", type=Path, help="模块耗时权重 JSON 文件，单位为毫秒，优先于计时文件。")
        command.epilog = ("诊断中的 duration_balance 仅统计普通分片的预计耗时。"
                          "失衡比为最大耗时除以平均耗时，缺少可用计时时不估算。")
    run_cli = sub.add_parser("run")
    run_cli.add_argument("--admission", type=Path, required=True)
    run_cli.add_argument("--source", type=Path, required=True)
    run_cli.add_argument("--board", type=Path, required=True)
    run_cli.add_argument("--role", required=True)
    run_cli.add_argument("--output", type=Path, required=True)
    run_cli.add_argument("--site", type=Path)
    for name in ("native-start", "native-terminal"):
        native_cli = sub.add_parser(name)
        for key in ("admission", "source", "board", "output"):
            native_cli.add_argument("--" + key, type=Path, required=True)
    join_cli = sub.add_parser("join")
    join_cli.add_argument("--admission", type=Path, required=True)
    join_cli.add_argument("--evidence", type=Path, required=True)
    join_cli.add_argument("--validation-result", required=True)
    join_cli.add_argument("--expected-sha", required=True)
    join_cli.add_argument("--source", type=Path)
    join_cli.add_argument("--role-artifacts", type=Path)
    export_cli = sub.add_parser("export-source-baseline")
    export_cli.add_argument("--source", type=Path, required=True)
    export_cli.add_argument("--revision", required=True)
    baseline_cli = sub.add_parser("generate-skip-baseline")
    for key in ("source", "events", "collection-xml", "collection-events"):
        baseline_cli.add_argument("--" + key, type=Path, required=True)
    for key in ("revision", "collection-revision", "collection-at"):
        baseline_cli.add_argument("--" + key, required=True)
    retirement_cli = sub.add_parser("generate-retired-host-baseline")
    for key in ("predecessor", "source"):
        retirement_cli.add_argument("--" + key, type=Path, required=True)
    retirement_cli.add_argument("--revision", required=True)
    precheck_cli = sub.add_parser(
        "skip-blob-precheck",
        help="compare admitted skip module blobs with one ops revision")
    precheck_cli.add_argument("--ops-checkout", type=Path, required=True)
    precheck_cli.add_argument("--ops-rev", required=True)
    precheck_cli.add_argument("--ci-rev")
    weights_cli = sub.add_parser("previous-ordinary-weights")
    weights_cli.add_argument("--output", type=Path, required=True)
    weights_cli.add_argument("--timing-output", type=Path, required=True)
    board_cli = sub.add_parser(
        "board-revision",
        help="print the Board SHA a sealed admission names, after verifying the seal")
    board_cli.add_argument("--admission", type=Path, required=True)
    board_cli.add_argument("--expect-sha256", required=True)
    publish_cli = sub.add_parser("publish-ordinary-weights")
    publish_cli.add_argument("--admission", type=Path, required=True)
    publish_cli.add_argument("--evidence", type=Path, required=True)
    publish_cli.add_argument("--output", type=Path, required=True)
    for command in (create, aggregate_cli, check, expand_cli, run_cli, join_cli):
        command.add_argument("--diagnostics-json", action="store_true",
                             help="仅输出一个脱敏 JSON 对象，包含分片统计、制品状态和配置覆盖项。")
    return parser.parse_args()


def _diagnostics(args):
    overrides = [name for name in DIAGNOSTIC_OVERRIDES if getattr(args, name, None)]
    if args.command == "run" and os.environ.get("PYTEST_ADDOPTS"):
        overrides.append("pytest_addopts")
    return {"schema": 1, "command": args.command, "release_acceptance": False,
            "config_overrides": overrides, "artifacts": {"load": "not_attempted", "save": "not_requested"},
            "shard_counts": None, "collected_count": None, "imbalance_ratio": None}


def _emit_diagnostics(report, code):
    if code < 0:
        # Keep the raw subprocess signal in pytest_exit_code.
        code = 128 - code
    counts = report["shard_counts"]
    if counts:
        total = sum(counts.values())
        report["collected_count"] = total
        if total:
            report["imbalance_ratio"] = max(counts.values()) * len(counts) / total
    report.update(exit_code=code, status="OK" if code == 0 else "REJECTED")
    print(json.dumps(report, sort_keys=True))
    return code


def _quiet_shard_command(args, report):
    # Recorder helpers print identifiers. Git and pytest also inherit OS streams.
    with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
        stdout, stderr = os.dup(1), os.dup(2)
        try:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
            return _shard_command(args, report)
        finally:
            os.dup2(stdout, 1)
            os.dup2(stderr, 2)
            os.close(stdout)
            os.close(stderr)


def _shard_command(args, report):
    # Historical policy replay initializes artifacts after cli.
    from .artifacts import load_artifact, optional_weights

    artifacts = report["artifacts"] if report is not None else None
    if args.command in ("plan", "expand"):
        require(args.shards > 0, "invalid shard capacity")
        if args.command == "plan":
            result = plan(args.source, load_artifact(args.context, artifacts),
                          args.shards, args.serial_module, timing=args.timing,
                          weights=optional_weights(args.weights, artifacts))
            used_weights = detach_ordinary_weights(result)
            planned = result
        else:
            result = expand(load_artifact(args.targets, artifacts), args.source, args.board,
                            args.runner, args.capacity, args.shards, timing=args.timing,
                            weights=optional_weights(args.weights, artifacts),
                            validation_only=args.validation_only,
                            ops_source=getattr(args, "ops_source", None))
            planned = result["ops_plan"]
            used_weights = result.get("ordinary_weights")
        if report is not None and planned is not None:
            report["module_counts"] = {a["id"]: len(a["modules"]) for a in planned["assignments"]}
            report["weighted"] = used_weights is not None
            report["duration_balance"] = duration_balance(planned["assignments"], used_weights)
        return result
    if args.command in ("aggregate", "verify-plan"):
        value = load_artifact(args.plan, artifacts)
        require_shard_indices(value.get("assignments"))
        result = aggregate(value, args.reference, args.shard)
        ordinary = result
    else:
        admission = load_artifact(args.admission, artifacts)
        if args.command == "run":
            return execute(admission, args.source, args.board, args.role, args.output,
                           args.site or Path(sysconfig.get_paths()["purelib"]), diagnostics=report)
        bindings = (load_artifact(args.role_artifacts, artifacts, key="role_artifacts")
                    if args.role_artifacts is not None and admission["mode"] == "sharded" else None)
        result = join(admission, args.evidence, args.validation_result, args.expected_sha,
                      args.source, bindings)
        ordinary = result.get("ordinary")
    if report is not None and ordinary is not None:
        report["shard_counts"] = ordinary["plan_summary"]["shard_counts"]
    return result["plan_summary"] if args.command == "verify-plan" else result


def main():
    args = _parse_args()
    if args.command == "balance":
        from .balance import balance_command
        return balance_command(args)
    if args.command == "skip-blob-precheck":
        return skip_blob_precheck_command(args)
    if args.command == "previous-ordinary-weights":
        return previous_ordinary_weights_command(args)
    if args.command == "publish-ordinary-weights":
        return publish_ordinary_weights_command(args)
    if args.command == "board-revision":
        return board_revision_command(args)
    report = _diagnostics(args) if getattr(args, "diagnostics_json", False) else None
    try:
        if args.command == "export-source-baseline":
            result = export_source_baseline(args.source, args.revision)
        elif args.command == "generate-retired-host-baseline":
            result = generate_retired_host_baseline(args.predecessor, args.source, args.revision)
        elif args.command == "generate-skip-baseline":
            result = generate_skip_baseline(
                args.source, args.revision, args.events, args.collection_xml,
                args.collection_events, args.collection_revision, args.collection_at)
        elif args.command in ("native-start", "native-terminal"):
            function = native_start if args.command == "native-start" else native_terminal
            result = function(read_json(args.admission), args.source, args.board, args.output)
        elif report is not None:
            result = _quiet_shard_command(args, report)
            return _emit_diagnostics(report, result if args.command == "run" else 0)
        else:
            result = _shard_command(args, None)
            if args.command == "run":
                return result
    except (ValueError, OSError, LookupError, TypeError, AttributeError, RecursionError,
            OverflowError, configparser.Error, subprocess.SubprocessError) as error:
        if args.command == "expand" and report is None:
            from .support import rejection
            rejection(str(error))
        if args.command in ("run", "native-start", "native-terminal"):
            try:
                retain_rejection(args, error)
            except (ValueError, OSError) as retained_error:
                if report is None:
                    print(json.dumps({"diagnostic_retention": "FAILED",
                                      "error_class": type(retained_error).__name__}), file=sys.stderr)
        if report is not None:
            return _emit_diagnostics(report, 1)
        problem = "分片计划或执行证据校验失败" if args.command == "verify-plan" else str(error)
        print(json.dumps({"status": "REJECTED", "release_acceptance": False,
                          "problem": problem}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0
