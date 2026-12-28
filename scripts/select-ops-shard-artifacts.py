#!/usr/bin/env python3
"""Select exact download IDs for the sealed plan and this run's latest completed jobs."""

import json
import os
from pathlib import Path
import sys

from pytest_shards.artifacts import select
from pytest_shards.reporting import envelope
from pytest_shards.support import read_json, require


def main():
    admission_path, jobs_path, artifacts_path, output = map(Path, sys.argv[1:])
    admission = envelope(read_json(admission_path))
    require(
        admission["admission_sha256"] == os.environ["ADMISSION_SHA256"],
        "plan job admission digest differs",
    )
    jobs = [row for page in read_json(jobs_path) for row in page["jobs"]]
    artifacts = [row for page in read_json(artifacts_path) for row in page["artifacts"]]
    validation_only = (
        admission.get("validation_only") is True
        or os.environ.get("VALIDATION_ONLY", "").strip().lower() == "true"
    )
    builds = (
        []
        if validation_only
        else (
            json.loads(os.environ["BUILDS"])
            or json.loads(os.environ.get("SELECTION", "[]"))
        )
    )
    validation_result = os.environ.get("VALIDATION_RESULT", "success")
    selected = select(
        admission,
        jobs,
        artifacts,
        int(os.environ["GITHUB_RUN_ATTEMPT"]),
        builds,
        validation_result=validation_result,
        validation_only=validation_only,
    )
    with output.open("x") as handle:
        json.dump(selected, handle, sort_keys=True)
    ids = [
        str(row["artifact_id"])
        for row in selected.values()
        if row["artifact_id"] is not None
    ]
    print("ids=" + ",".join(ids))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(
            json.dumps(
                {
                    "status": "REJECTED",
                    "release_acceptance": False,
                    "problem": str(error),
                }
            ),
            file=sys.stderr,
        )
        raise SystemExit(1) from None
