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
    builds = json.loads(os.environ["BUILDS"]) or json.loads(os.environ["SELECTION"])
    selected = select(
        admission, jobs, artifacts, int(os.environ["GITHUB_RUN_ATTEMPT"]), builds
    )
    with output.open("x") as handle:
        json.dump(selected, handle, sort_keys=True)
    print("ids=" + ",".join(str(row["artifact_id"]) for row in selected.values()))


if __name__ == "__main__":
    main()
