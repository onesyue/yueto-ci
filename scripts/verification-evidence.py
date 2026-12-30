#!/usr/bin/env python3
"""Bind reusable validation to an exact source, policy, workflow, hosted image family and input plan."""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import os
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_SCRIPTS = str(Path(__file__).resolve().parent)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
from source_evidence import HEX64, decode_json

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import (
    EVIDENCE_COMPARE_FILE_LIMIT,
    EVIDENCE_MAX_CANDIDATES,
    GITHUB_API_ORIGIN,
    GITHUB_HTTP_TIMEOUT_SECONDS,
    LOG_HEADER_BYTE_LIMIT,
    VALIDATION_IMAGE_WORKERS,
)

WORKFLOW_PATH = ".github/workflows/build.yml"
SHA40 = re.compile(r"^[0-9a-f]{40}$")
NUMERIC_IMAGE_VERSION = re.compile(r"^[0-9]+(?:\.[0-9]+)+$")
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
ENV_LINE = r"^\d{{4}}-\d{{2}}-\d{{2}}T[0-9:.]+Z +{key}:(?: (?P<value>[^\r\n]*))?[ \t]*\r?$"
IMAGE_NAME = re.compile(
    r"##\[group\]Runner Image\s*\n\S+Z Image: (?P<image>[A-Za-z0-9._-]+)"
)
IMAGE_VERSION = re.compile(
    r"##\[group\]Runner Image\s*\n(?:.*\n){0,3}?\S+Z Version: (?P<version>[0-9.]+)"
)
OPS_SINGLE_SERVICES = frozenset({"yueops-web", "checkin-api", "yue-bot"})
OPS_FAMILY_SERVICES = frozenset({"yueops", *OPS_SINGLE_SERVICES})

# Residual inputs to validate itself. Freshness is independently required.
NOT_REPRODUCED_BY_IDENTITY = (
    "wall-clock dates, expiry and timezone windows in product tests",
    "PyPI, npm/pnpm and Go module downloads on a cold cache, including locked dependencies",
    "Node 24 and host Python 3.13 patch selection, browser downloads and apt package indexes",
    "which ordinary group each module ran in (timing-balanced; the module set is bound)",
    "the hosted VM minor image patch (major image family, OS and architecture are bound)",
)

# These jobs run on the hosted VM itself, so its major image family is an input.
# Every other required job (validate-*, select-*) runs inside the toolchain
# container pinned by digest in build.yml, which the workflow SHA-256 in the
# binding already fixes. GitHub rolls minor VM patches out per job, so binding
# the major family (ubuntu24 + Linux + X64) avoids false 40-job cache misses.
HOST_IMAGE_JOBS = frozenset({"plan", "validation-evidence", "validate-yueboard-e2e"})

# yueto-ci files and prefixes that no reused job (toolchain-image, plan,
# validate-*, select-*, validation-evidence, freshness) reads: they run only
# after validation, in scheduled observers, or in yueto-ci's own policy CI.
# tests/test_input_shadow_policy.py proves every entry stays post-validation.
POST_VALIDATION_PATHS = frozenset({
    "AGENTS.md",
    "README.md",
    ".github/dependabot.yml",
    ".gitleaks.toml",
    ".gitleaksignore",
    ".quality/complexity-baseline.json",
    "policy/weekly-vuln-scan-targets.json",
    "requirements-audit.txt",
    "requirements-policy.txt",
    "requirements-quality.txt",
    "scripts/actions-retention.py",
    "scripts/audit_live_sbom_digests.py",
    "scripts/check-policy.sh",
    "scripts/check_flag_manifest.py",
    "scripts/check_step_timeouts.py",
    "scripts/check_workflow_pins.py",
    "scripts/check_workflow_security.py",
    "scripts/lib/policy_cli.py",
    "scripts/ci_check_hosted.py",
    "scripts/ci_check_ops_base.py",
    "scripts/ci-failure-clusters.py",
    "scripts/complexity-ratchet.py",
    "scripts/find-dispatched-workflow-run.py",
    "scripts/flake-ledger.py",
    "scripts/gate_timing.py",
    "scripts/ghcr-retention.py",
    "scripts/head_scan_policy.py",
    "scripts/input_fingerprint/test_dockerfile_boundaries.py",
    "scripts/input_fingerprint/test_fingerprint_cli.py",
    "scripts/install-verified-dart.sh",
    "scripts/install-verified-deadcode.sh",
    "scripts/install-verified-uv.sh",
    "scripts/merge-hygiene-audit.py",
    "scripts/native_node_contract/test_contract_boundaries.py",
    "scripts/native_node_contract/test_contract_report.py",
    "scripts/plan-rescan-targets.py",
    "scripts/plan-yueops-master-validate.py",
    "scripts/release_pr.py",
    "scripts/resolve-deployed-yueops-revision.py",
    "scripts/run-policy-docker.sh",
    "scripts/run-policy-tests.py",
    "scripts/scan-yueto-ci-gitleaks.sh",
    "scripts/scanner-tool-versions.sh",
    "scripts/select-existing-yueops-validate-run.py",
    "scripts/sign-release-blob.sh",
    "scripts/verify-promoted-supply-chain.sh",
    "scripts/verify-selected-toolchain.sh",
    "scripts/weekly-vuln-scan.py",
    "scripts/weekly_scan_deadman.py",
    ".github/workflows/alert-chain-deadman.yml",
    ".github/workflows/board-visual-capture.yml",
    ".github/workflows/client-core-matrix.yml",
    ".github/workflows/gitleaks.yml",
    ".github/workflows/hy2-probe.yml",
    ".github/workflows/image-rescan.yml",
    ".github/workflows/policy-ci.yml",
    ".github/workflows/quality-ratchet.yml",
    ".github/workflows/retention.yml",
    ".github/workflows/yueops-master-validate.yml",
    ".github/workflows/yueops-visual-capture.yml",
})
POST_VALIDATION_PREFIXES = (
    "docs/",
    "deadman/",
    "scripts/client_matrix/",
    "tests/",
    ".github/workflows/weekly-",
)
REUSE_WINDOW = dt.timedelta(hours=24)


def is_post_validation_path(path: str | None) -> bool:
    if (not isinstance(path, str) or "\\" in path or "\0" in path
            or any(part.strip() in {"", ".", ".."} for part in path.split("/"))):
        return False
    if path in POST_VALIDATION_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in POST_VALIDATION_PREFIXES)


def env_value(log: str, key: str) -> str | None:
    """The single runner-printed value of ``key``; None if absent or duplicated."""
    clean = ANSI.sub("", log)
    hits = re.findall(ENV_LINE.format(key=re.escape(key)), clean, re.M)
    return hits[0] if len(hits) == 1 else None


def image_version(log_head: str) -> str:
    m = IMAGE_VERSION.search(ANSI.sub("", log_head))
    return m.group("version") if m else ""


def normalize_image_family(raw: str) -> str:
    m = re.fullmatch(r"([a-z]+)-?([0-9]+)(?:\.[0-9]+)*", (raw or "").strip().lower())
    return f"{m.group(1)}{m.group(2)}" if m else ""


def host_image_family(log_head: str) -> str:
    clean = ANSI.sub("", log_head)
    ver = image_version(clean)
    if not NUMERIC_IMAGE_VERSION.fullmatch(ver):
        return ""
    m = IMAGE_NAME.search(clean)
    if not m:
        return ""
    return normalize_image_family(m.group("image"))


def _ts(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def _allowed_services(service: str) -> tuple[str, ...]:
    if service in OPS_SINGLE_SERVICES:
        return (service, "yueops")
    return (service,)


def inputs_digest(admission, selection, service, migration_base):
    # Run/attempt seal the original join. They do not change the test inputs.
    value = copy.deepcopy(admission)
    del value["admission_sha256"]
    contexts = [value["identity"]]
    if value["ops_plan"] is not None:
        contexts.append(value["ops_plan"]["context"])
        del value["ops_plan"]["plan_sha256"]
    for context in contexts:
        # The policy commit is bound by reusable_run instead: the same commit,
        # or a descendant whose only changes are post-validation paths.
        # Minor VM image patches roll per job; major family + OS + arch stay bound.
        del context["run_id"], context["run_attempt"], context["policy_revision"]
        context.pop("runner_image", None)
    # Timing weights only choose assignments.
    value.pop("ordinary_weights", None)
    # How this run was admitted is checked again by this run's own plan before
    # any reuse (a premerge is admitted by owner signature with validation_only;
    # the ship of the same SHA by signed-default-branch). It is not a test input.
    value.pop("validation_only", None)
    value.pop("admission_rule", None)
    if isinstance(value.get("validation_matrix"), list):
        for row in value["validation_matrix"]:
            if isinstance(row, dict) and row.get("validation") == "yueops":
                row.pop("ops_services", None)
                row.pop("ops_service", None)
    if value["ops_plan"] is not None:
        # Ordinary groups are re-balanced from the latest timings on every run,
        # so the same module set lands in different groups. Bind the exact
        # ordinary module set and group count; every non-ordinary assignment
        # (serial, ...) stays bound exactly.
        assignments = value["ops_plan"]["assignments"]
        ordinary = [a for a in assignments if str(a["id"]).startswith("ordinary-")]
        value["ops_plan"]["assignments"] = (
            [a for a in assignments if not str(a["id"]).startswith("ordinary-")]
            + [{"id": "ordinary-*", "groups": len(ordinary),
                "modules": sorted(m for a in ordinary for m in a["modules"])}])
    canonical_service = "yueops" if service in OPS_FAMILY_SERVICES else service
    canonical_selection = selection
    if (service in OPS_FAMILY_SERVICES and isinstance(selection, list) and selection
            and all(isinstance(r, dict) and r.get("service") in OPS_SINGLE_SERVICES
                    and r.get("validation") == "yueops"
                    and set(r) <= {"service", "repo", "ref", "validation"}
                    for r in selection)
            and len({(r.get("repo"), r.get("ref")) for r in selection}) == 1):
        first = selection[0]
        canonical_selection = [{"validation": "yueops", "repo": first.get("repo"), "ref": first.get("ref")}]
    data = json.dumps([value, canonical_selection, canonical_service, migration_base],
                      sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def eligible_run(current, run, now):
    if not isinstance(run, dict) or not isinstance(run.get("created_at"), str):
        return False
    try:
        age = now - _ts(run["created_at"])
    except (TypeError, ValueError, OverflowError):
        return False
    return (type(run.get("id")) is int and run["id"] > 0 and run["id"] != current["run_id"]
            and type(run.get("run_attempt")) is int and run["run_attempt"] > 0
            and isinstance(run.get("head_repository"), dict)
            and run["head_repository"].get("full_name") == current["repository"]
            and run.get("path") == WORKFLOW_PATH and run.get("event") == "workflow_dispatch"
            and run.get("head_branch") == current["default_branch"]
            and isinstance(run.get("head_sha"), str) and SHA40.fullmatch(run["head_sha"]) is not None
            and run.get("status") == "completed" and run.get("conclusion") == "success"
            and dt.timedelta() <= age <= REUSE_WINDOW)


def same_validation_policy(current, run, api):
    """The prior run's yueto-ci commit validates exactly like this run's.

    Same commit, or an ancestor whose diff to this commit touches only
    post-validation paths (renames count both names). Anything else, a
    diverged or truncated comparison, or an API error, means full validation.
    """
    prior, head = run["head_sha"], current["head_sha"]
    if prior == head:
        return True
    diff = api.get(f"compare/{prior}...{head}")
    if not isinstance(diff, dict):
        return False
    files = diff.get("files")
    if (diff.get("status") != "ahead" or diff.get("behind_by") != 0
            or type(diff["behind_by"]) is not int or type(diff.get("total_commits")) is not int
            or not isinstance(files, list) or not files or len(files) >= EVIDENCE_COMPARE_FILE_LIMIT
            or not isinstance(diff.get("commits"), list) or not diff["commits"]
            or diff["total_commits"] != len(diff["commits"])):
        return False
    for entry in files:
        if (not isinstance(entry, dict) or not isinstance(entry.get("status"), str)
                or not entry["status"].strip() or not is_post_validation_path(entry.get("filename"))):
            return False
        if ((entry.get("status") == "renamed" or "previous_filename" in entry)
                and not is_post_validation_path(entry.get("previous_filename"))):
            return False
    return True


def hosted_success(job):
    return (job.get("status") == "completed" and job.get("conclusion") == "success"
            and job.get("labels") == ["ubuntu-24.04"]
            and job.get("runner_group_name") == "GitHub Actions")


def _expected_image_family(current: dict) -> str:
    if not NUMERIC_IMAGE_VERSION.fullmatch(str(current.get("image_version") or "")):
        return ""
    if (current.get("runner_os") or "Linux") != "Linux":
        return ""
    if (current.get("runner_arch") or "X64") != "X64":
        return ""
    return normalize_image_family(current.get("image_os") or "ubuntu-24.04")


def matching_candidate(current, run, api):
    expected_family = _expected_image_family(current)
    if not expected_family:
        return False
    attempt = run["run_attempt"]
    jobs = api.get(f"actions/runs/{run['id']}/attempts/{attempt}/jobs?per_page=100")
    if not isinstance(jobs, dict) or not isinstance(jobs.get("jobs"), list):
        return False
    rows = jobs["jobs"]
    if (type(jobs.get("total_count")) is not int or jobs["total_count"] != len(rows)
            or any(not isinstance(job, dict) or not isinstance(job.get("name"), str) for job in rows)):
        return False
    names = ["plan", "validation-evidence", *current["validation_jobs"]]
    required = [job for job in rows if job["name"] in names]
    if (not current["validation_jobs"] or sorted(job["name"] for job in required) != sorted(set(names))
            or len(names) != len(set(names))
            or not all(hosted_success(job) and type(job.get("run_attempt")) is int
                       and job["run_attempt"] == attempt and type(job.get("id")) is int
                       and job["id"] >= 0 for job in required)):
        return False
    if not selection_verdicts_present(current, run, api):
        return False
    plan = next(job for job in required if job["name"] == "plan")
    log = api.get(f"actions/jobs/{plan['id']}/logs", raw=True)
    allowed_services = _allowed_services(current["service"])
    if (env_value(log, "SERVICE") not in allowed_services
            or env_value(log, "REF_OVERRIDE") != current["ref"]
            or env_value(log, "EVENT_NAME") != "workflow_dispatch"
            or env_value(log, "VALIDATION_IDENTITY") != current["binding"]):
        return False

    def same_image(job):
        if job["name"] not in HOST_IMAGE_JOBS:
            return True
        header = api.get(f"actions/jobs/{job['id']}/logs", raw=True, limit=LOG_HEADER_BYTE_LIMIT)
        return host_image_family(header) == expected_family

    with ThreadPoolExecutor(max_workers=VALIDATION_IMAGE_WORKERS) as pool:
        return all(pool.map(same_image, required))


def selection_verdicts_present(current, run, api):
    """publish downloads ops-selection-<run>-<attempt>-<service>; require each one live.

    2026-12-26: run 51933285852 attempt 2 (a `gh run rerun --failed`) reported its
    carried-over select-* jobs at run_attempt=2, but their artifacts kept the
    attempt-1 name. Reuse passed and every publish job failed at "Download this
    service selection verdict" (run 51937754134).
    """
    services = [name.removeprefix("select-") for name in current["validation_jobs"]
                if name.startswith("select-")]
    if not services:
        return True
    payload = api.get(f"actions/runs/{run['id']}/artifacts?per_page=100")
    if not isinstance(payload, dict) or not isinstance(payload.get("artifacts"), list):
        return False
    rows = payload["artifacts"]
    if type(payload.get("total_count")) is not int or payload["total_count"] != len(rows):
        return False
    live = {row.get("name") for row in rows if isinstance(row, dict) and row.get("expired") is False}
    return all(f"ops-selection-{run['id']}-{run['run_attempt']}-{svc}" in live for svc in services)


def reusable_run(current, api, now):
    if (not current["enabled"] or not SHA40.fullmatch(current["ref"])
            or not SHA40.fullmatch(current["head_sha"]) or not _expected_image_family(current)
            or not re.fullmatch(r"[0-9a-f]{64}:[0-9a-f]{64}", current["binding"])):
        return None
    since = (now - REUSE_WINDOW).strftime("%Y-%m-%dT%H:%M:%SZ")
    response = api.get(f"actions/workflows/build.yml/runs?branch={current['default_branch']}"
                       f"&event=workflow_dispatch&status=success&created=%3E%3D{since}"
                       "&per_page=100")
    if not isinstance(response, dict) or not isinstance(response.get("workflow_runs"), list):
        return None
    runs = response["workflow_runs"]
    if any(not isinstance(run, dict) or not isinstance(run.get("display_title"), str) for run in runs):
        return None
    allowed_services = _allowed_services(current["service"])
    titles = [f"Build & publish images {svc} {current['ref']}" for svc in allowed_services]
    named = [
        run for run in runs
        if any(
            run.get("display_title") == title
            or (run.get("display_title") or "").startswith(title + " [nonce:")
            for title in titles
        )
    ]
    exact_prefix = titles[0]
    named.sort(
        key=lambda run: (
            run.get("head_sha") != current["head_sha"],
            not (run.get("display_title") or "").startswith(exact_prefix),
        )
    )
    for run in named[:EVIDENCE_MAX_CANDIDATES]:
        if (eligible_run(current, run, now) and same_validation_policy(current, run, api)
                and matching_candidate(current, run, api)):
            return run
    return None


def validation_job_names(matrix: list[dict]) -> list[str]:
    """Mirror the validate job's `name:` expression in build.yml."""
    return sorted(
        (f"validate-yueboard-{m['board_role']}" if m.get("board_role")
         else f"validate-yueops-{m['ops_role']}"
         if m.get("ops_role") and m["ops_role"] != "legacy"
         else f"validate-yue-node-{m['node_profile']}" if m.get("node_profile")
         else f"validate-{m['validation']}")
        for m in matrix
    )


class Api:
    def __init__(self, repository: str, token: str):
        self.base = f"{GITHUB_API_ORIGIN}/repos/{repository}"
        self.token = token

    def get(self, path: str, raw: bool = False, limit: int | None = None):
        req = urllib.request.Request(self.base + "/" + path, headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        # Actions log downloads redirect to signed storage URLs.
        req.add_unredirected_header("Authorization", f"Bearer {self.token}")
        with urllib.request.urlopen(req, timeout=GITHUB_HTTP_TIMEOUT_SECONDS) as response:
            data = response.read(limit) if limit else response.read()
        return data.decode("utf-8", "replace") if raw else decode_json(data)


def _required(env, key):
    value = env.get(key)
    if not value or not value.strip() or "\0" in value:
        raise ValueError("缺少必要的证据参数")
    return value


def _rows(value, *fields):
    if not isinstance(value, list) or not all(
        isinstance(row, dict) and all(isinstance(row.get(k), str) and row[k].strip() for k in fields)
        for row in value
    ):
        raise ValueError("证据矩阵字段无效")
    return value


def _check_identity(context, digest):
    # Check the join fields before inputs_digest removes run-specific bookkeeping.
    if (not isinstance(digest, str) or not HEX64.fullmatch(digest)
            or not isinstance(context, dict)
            or not isinstance(context.get("policy_revision"), str)
            or not SHA40.fullmatch(context["policy_revision"])
            or any(not isinstance(context.get(k), str) or not re.fullmatch(r"[1-9][0-9]*", context[k])
                   for k in ("run_id", "run_attempt"))):
        raise ValueError("验证身份字段无效")


def _run(command):
    env = os.environ
    admission_path = Path(_required(env, "RUNNER_TEMP")) / "ops-admission.json"
    if not admission_path.is_file():
        raise ValueError("缺少准入证据")
    admission = decode_json(admission_path.read_bytes())
    matrix = _rows(admission["validation_matrix"], "validation", "ref")
    selection = _rows(decode_json(env["EVIDENCE_SELECTION"]), "service", "validation", "ref")
    service = _required(env, "EVIDENCE_SERVICE")
    if command == "identity":
        _check_identity(admission["identity"], admission["admission_sha256"])
        plan = admission["ops_plan"]
        if plan is not None:
            _check_identity(plan["context"], plan["plan_sha256"])
        inputs = inputs_digest(admission, selection, service, env["EVIDENCE_BASE"])
        workflow = hashlib.sha256(Path(WORKFLOW_PATH).read_bytes()).hexdigest()
        print(f"binding={workflow}:{inputs}")
        return
    builds = _rows(decode_json(env["EVIDENCE_BUILDS"]), "service", "validation", "ref")
    # Candidate builds may omit the ref override. Only an exact SHA can be reused.
    if not SHA40.fullmatch(env["EVIDENCE_REF"]):
        print("Full validation required")
        return
    for key in ("GITHUB_REPOSITORY", "DEFAULT_BRANCH", "GITHUB_RUN_ID"):
        _required(env, key)
    group = {row["validation"] for row in matrix}
    flags = {"yue-node": "REUSE_YUE_NODE", "yueops": "REUSE_YUEOPS", "yueboard": "REUSE_YUEBOARD"}
    flag = flags.get(next(iter(group)), "") if len(group) == 1 else ""
    enabled = bool(flag) and env.get(flag, "").strip().lower() != "false"
    validation_only = env.get("VALIDATION_ONLY", "").strip().lower() == "true"
    promote = env.get("EVIDENCE_PROMOTE") == "true"
    if validation_only:
        covered = (bool(matrix) and not builds
                   and all(row["validation"] in group and row["ref"] == env["EVIDENCE_REF"]
                           for row in matrix)
                   and all(row.get("validation") in group and row.get("ref") == env["EVIDENCE_REF"]
                           for row in selection))
    else:
        planned_ops = {row["service"] for row in builds if row["validation"] == "yueops"}
        covered = (bool(builds) and all(row["validation"] in group and row["ref"] == env["EVIDENCE_REF"]
                                        for row in builds)
                   and planned_ops == {row["service"] for row in selection})
    current = {
        "repository": env["GITHUB_REPOSITORY"], "run_id": int(env["GITHUB_RUN_ID"]),
        "head_sha": env["GITHUB_SHA"], "default_branch": env["DEFAULT_BRANCH"],
        "service": service, "ref": env["EVIDENCE_REF"],
        "binding": env["VALIDATION_IDENTITY"], "image_version": env.get("ImageVersion", ""),
        "image_os": env.get("ImageOS", ""), "runner_os": env.get("RUNNER_OS", ""),
        "runner_arch": env.get("RUNNER_ARCH", ""),
        "validation_jobs": validation_job_names(matrix) + ["select-" + row["service"] for row in selection],
        "enabled": enabled and covered and (promote or validation_only)
                   and env["GITHUB_REF"] == "refs/heads/" + env["DEFAULT_BRANCH"]
                   and all(row["ref"] == env["EVIDENCE_REF"] for row in matrix),
    }
    try:
        run = reusable_run(current, Api(current["repository"], env["GH_TOKEN"]), dt.datetime.now(dt.timezone.utc))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # Log only the error class: storage redirects may include signed URLs.
        print(f"Evidence lookup unavailable ({type(exc).__name__}). Full validation required.")
        return
    if run:
        summary = _required(env, "GITHUB_STEP_SUMMARY")
        output = _required(env, "GITHUB_OUTPUT")
        message = f"REPRODUCED_BY_IDENTITY from run {run['id']} attempt {run['run_attempt']}"
        with open(summary, "a") as out:
            print(message, file=out)
            for residual in NOT_REPRODUCED_BY_IDENTITY:
                print(f"- Original run observed {residual}", file=out)
        with open(output, "a") as out:
            print(f"attempt={int(run['run_attempt'])}\nrun={int(run['id'])}", file=out)
        print(message)
    else:
        print("Full validation required")


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ("identity", "decide"):
        print("请选择 identity 或 decide", file=sys.stderr)
        return 1
    try:
        _run(sys.argv[1])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        print("验证证据缺失、格式错误或无法读写", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
