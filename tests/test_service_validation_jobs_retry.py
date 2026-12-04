"""validation-evidence: the jobs listing read retries GitHub 5xx (K60).

Run 47234694857 (yueops train15, 12-04) failed after all 43 validation jobs
passed because `gh api .../jobs` returned HTTP 502 and the collector got no
"jobs" key. The read goes through scripts/ci-retry.sh; refusals and 4xx still
fail on the first attempt.
"""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "build.yml"
RETRY = ROOT / "scripts" / "ci-retry.sh"


def _collect_step() -> str:
    doc = yaml.safe_load(WORKFLOW.read_text())
    for job in doc["jobs"].values():
        for step in job.get("steps", []):
            if step.get("name") == "Collect service validation conclusions":
                return step["run"]
    raise AssertionError("Collect service validation conclusions step missing")


def _run_with_fake_gh(stderr_first: str) -> tuple[subprocess.CompletedProcess, int]:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        state = tmp_path / "count"
        gh = tmp_path / "gh"
        gh.write_text(
            "#!/usr/bin/env bash\n"
            f"n=$(cat {state} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {state}\n"
            f"if [ $n -eq 1 ]; then echo '{stderr_first}' >&2; exit 1; fi\n"
            "echo '[{\"jobs\": []}]'\n"
        )
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
        env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}")
        result = subprocess.run(
            ["bash", "-c", f"source {RETRY}; ci_retry 3 0 1 gh api x"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return result, int(state.read_text().strip())


class ServiceValidationJobsRetry(unittest.TestCase):
    def test_jobs_listing_goes_through_bounded_retry(self) -> None:
        run = _collect_step()
        self.assertIn("source scripts/ci-retry.sh", run)
        calls = [line for line in run.splitlines() if "gh api" in line]
        self.assertEqual(len(calls), 1)
        self.assertIn("ci_retry ", calls[0].split("gh api")[0])

    def test_http_502_is_retried(self) -> None:
        result, calls = _run_with_fake_gh("gh: Server Error (HTTP 502)")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '[{"jobs": []}]')
        self.assertEqual(calls, 2)

    def test_http_403_fails_first_attempt(self) -> None:
        result, calls = _run_with_fake_gh(
            "gh: Resource not accessible by integration (HTTP 403)"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, 1)


if __name__ == "__main__":
    unittest.main()
