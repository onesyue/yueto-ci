"""Offline CLI checks for the workflow timeout policy and its JSON report."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CHECKER = Path(__file__).resolve().parents[1] / "scripts/check_step_timeouts.py"
VARIABLE = "TEST_STEP_TIMEOUT_MINUTES"
REFERENCE = "${{ fromJSON(env.TEST_STEP_TIMEOUT_MINUTES) }}"


def run_checker(path, *args):
    return subprocess.run(
        [sys.executable, CHECKER, path, *args],
        text=True,
        capture_output=True,
        check=False,
    )


def workflow(value, **job):
    step = {"name": "Test", "run": "pytest -q", "timeout-minutes": REFERENCE}
    return {"env": {VARIABLE: value}, "jobs": {"ci": {"steps": [step], **job}}}


class StepTimeoutBoundariesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)

    def summary(self, path, *, ok):
        result = run_checker(path, "--json")
        self.assertEqual(result.returncode, int(not ok))
        self.assertEqual(result.stderr, "")
        data = json.loads(result.stdout)
        self.assertIs(data["ok"], ok)
        self.assertIs(bool(data["errors"]), not ok)
        return data

    def test_timeout_inclusive_step_limits_and_quiet_default(self):
        path = self.tmp_path / "build.yml"
        for value in (1, "1", 360, "360"):
            with self.subTest(value=value):
                path.write_text(json.dumps(workflow(value)))
                default = run_checker(path)
                self.assertEqual((default.returncode, default.stdout, default.stderr), (0, "", ""))
                self.assertEqual(self.summary(path, ok=True), {"ok": True, "checked": 1, "errors": []})

    def test_timeout_rejects_noncanonical_or_out_of_range_minutes(self):
        path = self.tmp_path / "build.yml"
        for raw in (
            "0",
            "-1",
            "361",
            '"361"',
            "true",
            "null",
            "1.5",
            "1.0",
            "01",
            "+1",
            '" 1"',
            '"1 "',
            '"1e2"',
            "[]",
            "9" * 5000,
        ):
            with self.subTest(raw=raw[:30]):
                path.write_text(
                    f"env:\n  {VARIABLE}: {raw}\n"
                    "jobs:\n  ci:\n    steps:\n      - run: go test ./...\n"
                    f"        timeout-minutes: {REFERENCE}\n"
                )
                data = self.summary(path, ok=False)
                self.assertEqual(data["checked"], 1)
                self.assertIn(VARIABLE, data["errors"][0])
                self.assertNotIn("go test", data["errors"][0])

    def test_timeout_must_expire_before_explicit_job_budget(self):
        path = self.tmp_path / "build.yml"
        for minutes, ok in ((9, True), (10, False), (11, False)):
            with self.subTest(minutes=minutes):
                path.write_text(json.dumps(workflow(minutes, **{"timeout-minutes": 10})))
                data = self.summary(path, ok=ok)
                default = run_checker(path)
                self.assertEqual(default.returncode, int(not ok))
                self.assertEqual(default.stdout, "")
                self.assertEqual(default.stderr.splitlines(), data["errors"])

    def test_timeout_override_cannot_exceed_limit(self):
        path = self.tmp_path / "build.yml"
        for scope in ("job", "step"):
            with self.subTest(scope=scope):
                document = workflow("5")
                job = document["jobs"]["ci"]
                owner = job if scope == "job" else job["steps"][0]
                owner["env"] = {VARIABLE: "361"}
                path.write_text(json.dumps(document))
                self.assertIn(f"{scope} env", self.summary(path, ok=False)["errors"][0])

    def test_timeout_compares_the_effective_override_with_the_job_budget(self):
        path = self.tmp_path / "build.yml"
        document = workflow("25", **{"timeout-minutes": 10, "env": {VARIABLE: "5"}})
        path.write_text(json.dumps(document))
        self.assertEqual(self.summary(path, ok=True)["checked"], 1)
        document["jobs"]["ci"]["steps"][0]["env"] = {VARIABLE: "10"}
        path.write_text(json.dumps(document))
        self.assertIn("below job", self.summary(path, ok=False)["errors"][0])

    def test_timeout_invalid_workflow_reports_json_without_traceback(self):
        path = self.tmp_path / "build.yml"
        for raw in ("jobs: [", "{}", "jobs: {ci: {steps: [null]}}", "jobs: {}"):
            with self.subTest(raw=raw):
                path.write_text(raw)
                self.assertEqual(self.summary(path, ok=False)["checked"], 0)

    def test_malformed_yaml_cannot_overwrite_a_check(self):
        path = self.tmp_path / "build.yml"
        for raw in (
            b"\xff",
            b'jobs: {ci: {steps: [{run: "\\UFFFFFFFF"}]}}',
            b"jobs: {ci: {steps: [{run: pytest, run: echo}]}}",
            b"jobs: {ci: {}, ci: {steps: [{run: pytest}]}}",
        ):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                data = self.summary(path, ok=False)
                self.assertEqual(data["checked"], 0)
                self.assertIn(data["errors"], (["cannot read workflow"], ["invalid workflow YAML"]))
                default = run_checker(path)
                self.assertEqual((default.returncode, default.stdout), (1, ""))
                self.assertEqual(default.stderr.splitlines(), data["errors"])

    def test_invalid_job_beside_a_bounded_step_fails(self):
        path = self.tmp_path / "build.yml"
        for job in (
            {},
            {"steps": []},
            {"uses": "./.github/workflows/shared.yml", "steps": [{"run": "echo done"}]},
            {"steps": [{"name": "private-fixture"}]},
            {"steps": [{"run": " "}]},
            {"steps": [{"uses": "action", "run": "echo private-fixture"}]},
            {"steps": [{"name": ["private-fixture"], "run": "pytest"}]},
        ):
            with self.subTest(job=job):
                document = workflow(10)
                document["jobs"]["broken"] = job
                path.write_text(json.dumps(document))
                data = self.summary(path, ok=False)
                self.assertEqual(data["checked"], 1)
                self.assertIn("broken", data["errors"][0])
                self.assertNotIn("private-fixture", str(data))

    def test_reusable_workflow_and_unnamed_step_diagnostics(self):
        path = self.tmp_path / "build.yml"
        document = workflow(10)
        document["jobs"]["shared"] = {"uses": "./.github/workflows/shared.yml"}
        path.write_text(json.dumps(document))
        self.assertEqual(self.summary(path, ok=True)["checked"], 1)
        document["jobs"]["ci"]["steps"].append({"run": "pytest private-fixture"})
        path.write_text(json.dumps(document))
        data = self.summary(path, ok=False)
        self.assertIn("ci / step 2", data["errors"][0])
        self.assertNotIn("private-fixture", str(data) + run_checker(path).stderr)
        usage = run_checker(path, "--json", "--bad=private-fixture")
        self.assertEqual((usage.returncode, usage.stderr), (2, ""))
        self.assertNotIn("private-fixture", usage.stdout)
        self.assertFalse(json.loads(usage.stdout)["ok"])

    def test_sensitive_labels_use_job_and_step_numbers(self):
        path = self.tmp_path / "build.yml"
        steps = [{"name": "Bearer private-fixture", "run": "pytest"}]
        path.write_text(json.dumps({"jobs": {"secret-private-fixture": {"steps": steps}}}))
        data = self.summary(path, ok=False)
        self.assertTrue(data["errors"][0].startswith("job 1 / step 1:"))
        self.assertEqual(run_checker(path).stderr.splitlines(), data["errors"])

    def test_timeout_missing_and_literal_references_report_all_build_steps(self):
        path = self.tmp_path / "build.yml"
        steps = [
            {"name": "Test", "run": "pytest"},
            {"id": "build", "uses": "docker/build-push-action@v6", "timeout-minutes": 2},
            {"run": "echo done"},
        ]
        path.write_text(json.dumps(workflow("5", steps=steps)))
        data = self.summary(path, ok=False)
        self.assertEqual(data["checked"], 2)
        self.assertEqual([error.split(":")[0] for error in data["errors"]], ["ci / Test", "ci / build"])


if __name__ == "__main__":
    unittest.main()
