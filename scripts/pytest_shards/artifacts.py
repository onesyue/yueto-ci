"""Bind each matrix role to its latest actual job and immutable artifact in one workflow run."""

import re
from datetime import datetime

from .support import require, source_evidence


def load_artifact(path, status=None, *, key="load"):
    """Read one required JSON object. Never use its path or contents as a status."""
    if status is None:
        status = {}
    status[key] = "invalid"
    require(not path.is_symlink(), "symlink artifact")
    if not path.exists():
        status[key] = "missing"
        raise ValueError(f"missing artifact: {path.name}")
    require(path.is_file(), "invalid artifact")
    try:
        value = source_evidence.decode_json(path.read_bytes())
    except OSError:
        status[key] = "unreadable"
        raise
    require(isinstance(value, dict), "expected a JSON object")
    status[key] = "loaded"
    return value


def optional_weights(path, status):
    """A bad optional weight file still falls back to timing or stride."""
    if path is not None:
        try:
            return load_artifact(path, status, key="weights")
        except (ValueError, OSError):
            pass
    return None


def validation_passed(job, builds, service):
    if job.get("conclusion") == "success":
        return True
    if job.get("conclusion") != "failure" or not job.get("name", "").startswith(
        "validate-yueops"
    ):
        return False
    # Owned pytest failures in a shared Ops shard are re-raised by the
    # final per-owner steps. Setup, collection and shared failures stay red.
    failed = {
        s["name"] for s in job.get("steps", []) if s.get("conclusion") == "failure"
    }
    owned = {
        "Owned pytest verdict for " + b["service"]
        for b in builds
        if b["validation"] == "yueops"
    }
    return (
        bool(failed)
        and failed <= owned
        and "Owned pytest verdict for " + service not in failed
    )


UPLOAD = re.compile(
    r"Retain owned Ops evidence even after failure \(attempt ([1-9][0-9]*)\)"
)
FAILED_JOB_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out", "skipped"})


def _bind_uploaded_artifact(
    role, job, upload, attempt, artifacts, run, policy_revision
):
    name = f"ops-shard-{run}-{attempt}-{role}"
    matches = [item for item in artifacts if item["name"] == name]
    require(
        len(matches) == 1, "missing or duplicate artifact for latest job: " + role
    )
    item = matches[0]
    require(
        item["expired"] is False and type(item["id"]) is int and item["id"] > 0,
        "unavailable role artifact: " + role,
    )
    workflow = item["workflow_run"]
    require(
        workflow["id"] == run
        and workflow["head_sha"] == policy_revision
        and re.fullmatch(r"sha256:[0-9a-f]{64}", item["digest"] or ""),
        "artifact run, policy or digest differs: " + role,
    )
    begin, made, finish = [
        datetime.fromisoformat(t.replace("Z", "+00:00"))
        for t in (upload["started_at"], item["created_at"], upload["completed_at"])
    ]
    require(
        begin <= made <= finish,
        "artifact outside its producing upload step: " + role,
    )
    return {
        "attempt": str(attempt),
        "artifact_digest": item["digest"],
        "latest_job_id": job["id"],
        "latest_job_attempt": job["run_attempt"],
        "job_conclusion": job["conclusion"],
        "artifact_id": item["id"],
        "artifact_name": name,
    }


def _bind_unproduced_failed_role(role, job, uploads, planned, current_attempt):
    require(len(uploads) <= 1, "missing or duplicate role upload step: " + role)
    if uploads:
        upload, match = uploads[0]
        attempt = int(match[1])
        require(
            upload["status"] == "completed"
            and upload.get("conclusion") in FAILED_JOB_CONCLUSIONS
            and planned <= attempt <= job["run_attempt"] <= current_attempt,
            "invalid producing attempt or upload outcome: " + role,
        )
    else:
        require(
            planned <= job["run_attempt"] <= current_attempt,
            "invalid producing attempt or upload outcome: " + role,
        )
    return {
        "attempt": None,
        "artifact_digest": None,
        "latest_job_id": job["id"],
        "latest_job_attempt": job["run_attempt"],
        "job_conclusion": job["conclusion"],
        "artifact_id": None,
        "artifact_name": None,
    }


def select(
    admission,
    jobs,
    artifacts,
    current_attempt,
    builds=(),
    *,
    validation_result="success",
    validation_only=False,
):
    identity = admission["identity"]
    planned = int(identity["run_attempt"])
    run = int(identity["run_id"])
    roles = [
        row["ops_role"]
        for row in admission["validation_matrix"]
        if row["validation"] == "yueops"
    ]
    require(
        admission["mode"] == "sharded" and roles and len(set(roles)) == len(roles),
        "invalid Ops matrix roles",
    )
    is_validation_only = bool(
        validation_only or admission.get("validation_only") is True
    )
    effective_builds = () if is_validation_only else builds
    allow_failed = (
        is_validation_only or not effective_builds
    ) and validation_result != "success"
    selected = {}
    for role in roles:
        matches = [row for row in jobs if row["name"] == "validate-yueops-" + role]
        require(len(matches) == 1, "missing or duplicate latest role job: " + role)
        job = matches[0]
        passed = validation_passed(job, effective_builds, "")
        require(
            job["run_id"] == run
            and job["head_sha"] == identity["policy_revision"]
            and job["status"] == "completed"
            and (
                passed
                or (allow_failed and job.get("conclusion") in FAILED_JOB_CONCLUSIONS)
            ),
            "invalid role job identity or verdict: " + role,
        )
        # A retained job acquires a new job ID and run_attempt on a failed-only rerun.
        # Its original executed steps, including the attempt in the upload's name, survive.
        uploads = [
            (step, match)
            for step in job.get("steps", [])
            if (match := UPLOAD.fullmatch(step["name"]))
        ]
        if (
            not passed
            and allow_failed
            and (not uploads or uploads[0][0].get("conclusion") != "success")
        ):
            selected[role] = _bind_unproduced_failed_role(
                role, job, uploads, planned, current_attempt
            )
            continue
        require(len(uploads) == 1, "missing or duplicate role upload step: " + role)
        upload, match = uploads[0]
        attempt = int(match[1])
        require(
            upload["status"] == "completed"
            and upload["conclusion"] == "success"
            and planned <= attempt <= job["run_attempt"] <= current_attempt,
            "invalid producing attempt or upload outcome: " + role,
        )
        selected[role] = _bind_uploaded_artifact(
            role, job, upload, attempt, artifacts, run, identity["policy_revision"]
        )
    present_ids = [
        row["artifact_id"]
        for row in selected.values()
        if row["artifact_id"] is not None
    ]
    require(
        (allow_failed or len(present_ids) == len(roles))
        and len(set(present_ids)) == len(present_ids),
        "duplicate role artifact id",
    )
    return selected
