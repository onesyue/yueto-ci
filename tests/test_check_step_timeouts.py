"""Exercise the test/build timeout guard with actual Board and Docker steps."""
import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / "scripts/check_step_timeouts.py"
BUILD = ROOT / ".github/workflows/build.yml"
BOARD_RACE = "Validate YueBoard race"
REFERENCE = "${{ fromJSON(env.BOARD_TEST_STEP_TIMEOUT_MINUTES) }}"


class StepTimeoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.safe_load(BUILD.read_text())

    def run_workflow(self, content: bytes, *args):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "build.yml"
            path.write_bytes(content)
            return subprocess.run([sys.executable, str(CHECKER), *args, str(path)],
                                  text=True, capture_output=True, timeout=10, check=False)

    def run_guard(self, steps, minutes: str | None = "2"):
        workflow = {"env": {"BOARD_TEST_STEP_TIMEOUT_MINUTES": minutes},
                    "jobs": {"validate": {"steps": steps}}}
        return self.run_workflow(yaml.safe_dump(workflow).encode())

    def test_malformed_input_is_diagnosed_without_a_traceback(self):
        for content in (b"", b"\xff", b"jobs: [", b"jobs: []", b"env: []\njobs: {x: {}}",
                        b"jobs: !!map bad", b"jobs: !!bool bad",
                        b"jobs: {x: null}", b"jobs: {x: {steps: [null]}}",
                        b"jobs: {x: {steps: [{run: []}]}}",
                        b"jobs: {x: {steps: [{<<: {run: pytest, run: echo}}]}}",
                        b"jobs: {x: {steps: [{run: pytest, run: echo}]}}"):
            with self.subTest(content=content):
                result = self.run_workflow(content)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("workflow", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_only_reusable_jobs_can_omit_steps(self):
        workflow = {"env": {"BOARD_TEST_STEP_TIMEOUT_MINUTES": 2},
                    "jobs": {"validate": {"steps": [{"run": "pytest", "timeout-minutes": REFERENCE}]},
                             "other": {"uses": "./.github/workflows/shared.yml"}}}
        valid = self.run_workflow(yaml.safe_dump(workflow).encode())
        self.assertEqual((valid.returncode, valid.stdout, valid.stderr), (0, "", ""))
        for job in ({}, {"steps": None}, {"steps": []}, {"steps": {}}, {"uses": ""}):
            with self.subTest(job=job):
                workflow["jobs"]["other"] = job
                result = self.run_workflow(yaml.safe_dump(workflow).encode())
                self.assertEqual(result.returncode, 2)
                self.assertIn("other", result.stderr)
                self.assertIn("steps", result.stderr)

    def test_yaml_boolean_like_job_names_do_not_hide_missing_steps(self):
        result = self.run_workflow(f"""env:
  BOARD_TEST_STEP_TIMEOUT_MINUTES: 2
jobs:
  on: {{}}
  yes:
    steps:
      - run: pytest
        timeout-minutes: {REFERENCE}
""".encode())
        self.assertEqual(result.returncode, 2)
        self.assertIn("on: expected a nonempty steps list", result.stderr)

    def test_summary_counts_steps_without_copying_commands(self):
        steps = [{"run": "echo hello"}, {"run": "pytest", "timeout-minutes": REFERENCE}]
        workflow = {"env": {"BOARD_TEST_STEP_TIMEOUT_MINUTES": 2}, "jobs": {"构建🚀": {"steps": steps}}}
        good = self.run_workflow(yaml.safe_dump(workflow, allow_unicode=True).encode(), "--json")
        self.assertEqual((good.returncode, good.stderr), (0, ""))
        self.assertEqual(json.loads(good.stdout), {
            "tool": "check_step_timeouts", "checked": 1, "buckets": {}, "errors": [], "exit_code": 0,
        })
        steps.append({"run": "pytest --token=private"})
        workflow["env"]["BOARD_TEST_STEP_TIMEOUT_MINUTES"] = 0
        bad = self.run_workflow(yaml.safe_dump(workflow, allow_unicode=True).encode(), "--json")
        self.assertEqual((bad.returncode, bad.stderr), (1, ""))
        report = json.loads(bad.stdout)
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["checked"], 2)
        self.assertEqual(report["buckets"], {"timeout_reference": 1, "timeout_value": 1})
        self.assertIn("构建🚀 / step 3", report["errors"][1])
        self.assertNotIn("private", bad.stdout)

    def test_summary_distinguishes_no_executors_from_broken_input(self):
        for content, code, category in ((b"jobs: {x: {steps: [{run: echo}]}}", 1, "no_steps"),
                                        (b"jobs: {x: {}}", 2, "input_error"),
                                        (b"jobs: [private", 2, "input_error"),
                                        (b"\xff", 2, "input_error")):
            with self.subTest(content=content):
                result = self.run_workflow(content, "--json")
                self.assertEqual((result.returncode, result.stderr), (code, ""))
                report = json.loads(result.stdout)
                self.assertEqual(report["exit_code"], code)
                self.assertEqual(report["checked"], 0)
                self.assertEqual(report["buckets"], {category: 1})
                self.assertNotIn("private", result.stdout)

    def test_removed_board_budget_names_the_step(self):
        race = next(deepcopy(step) for step in self.workflow["jobs"]["validate"]["steps"]
                    if step.get("name") == BOARD_RACE)
        race["timeout-minutes"] = REFERENCE
        self.assertEqual(self.run_guard([race]).returncode, 0)
        del race["timeout-minutes"]
        rejected = self.run_guard([race])
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn(f"validate / {BOARD_RACE}: timeout-minutes", rejected.stderr)

    def test_direct_tests_builds_and_actions_require_a_named_budget(self):
        cases = [
            {"run": "go test -race ./..."}, {"run": "python -m pytest"},
            {"run": "pnpm run build"}, {"run": "docker buildx build ."},
            next(step for step in self.workflow["jobs"]["build"]["steps"] if step.get("id") == "build"),
        ]
        for step in cases:
            with self.subTest(step=step.get("uses") or step.get("run")):
                self.assertNotEqual(self.run_guard([step | {"timeout-minutes": 2}]).returncode, 0)
                self.assertEqual(self.run_guard([step | {"timeout-minutes": REFERENCE}]).returncode, 0)

    def test_undefined_or_nonpositive_budget_is_rejected(self):
        step = {"run": "go build ./...", "timeout-minutes": REFERENCE}
        for value in (None, "0", "1.5"):
            with self.subTest(value=value):
                self.assertNotEqual(self.run_guard([step], minutes=value).returncode, 0)

    def test_shell_file_checks_and_comments_are_not_test_executors(self):
        skipped = {"run": "# go test ./...\ntest -f receipt.json\npython scripts/pytest-timing.py summary"}
        result = self.run_guard([skipped])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no test or build steps found", result.stderr)
        self.assertEqual(self.run_guard([skipped, {"run": "npm test", "timeout-minutes": REFERENCE}]).returncode, 0)


if __name__ == "__main__":
    unittest.main()
