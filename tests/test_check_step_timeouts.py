"""Exercise the test/build timeout guard with actual Board and Docker steps."""
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

import yaml

from scripts.check_step_timeouts import timeout_errors

ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / "scripts/check_step_timeouts.py"
BUILD = ROOT / ".github/workflows/build.yml"
BOARD_RACE = "Validate YueBoard race"
REFERENCE = "${{ fromJSON(env.BOARD_TEST_STEP_TIMEOUT_MINUTES) }}"


class StepTimeoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.safe_load(BUILD.read_text())

    def run_guard(self, steps, minutes="2"):
        workflow = {"env": {"BOARD_TEST_STEP_TIMEOUT_MINUTES": minutes},
                    "jobs": {"validate": {"steps": steps}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "build.yml"
            path.write_text(yaml.safe_dump(workflow))
            return subprocess.run([sys.executable, str(CHECKER), str(path)],
                                  text=True, capture_output=True, timeout=10, check=False)

    def test_removed_board_budget_names_the_step(self):
        race = next(deepcopy(step) for step in self.workflow["jobs"]["validate"]["steps"]
                    if step.get("name") == BOARD_RACE)
        race["timeout-minutes"] = REFERENCE
        self.assertEqual(self.run_guard([race]).returncode, 0)
        del race["timeout-minutes"]
        rejected = self.run_guard([race])
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn(f"validate / {BOARD_RACE}: timeout-minutes", rejected.stderr)

    def test_missing_malformed_or_duplicate_fields_fail_without_input_echo(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "workflow.yml"
            for i, data in enumerate((None, b"", b"\xff", b"jobs: [private-marker", b"jobs: {}",
                                      b"jobs: {build: {steps: [null]}}", b"jobs: !!bool private-marker",
                                      b"jobs: !!int ''", b"jobs: !!timestamp private-marker",
                                      b"jobs: {'private-marker!': {steps: [{run: pytest}]}}",
                                      b"jobs: {build: {steps: [{run: pytest, run: echo}]}}")):
                if data is not None:
                    path.write_bytes(data)
                with self.subTest(index=i):
                    result = subprocess.run([sys.executable, str(CHECKER), str(path)], text=True,
                                            capture_output=True, timeout=10, check=False)
                    self.assertEqual(result.returncode, 1)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertNotIn("private-marker", result.stderr)

    def test_malformed_step_cannot_hide_beside_a_bounded_step(self):
        good = {"run": "pytest", "timeout-minutes": REFERENCE}
        for step in (None, [], {}, {"uses": 1}, {"run": []}, {"run": "x", "uses": "y"}, {"run": " "},
                     {"run": "echo ok", "env": {1: "ignored"}}):
            result = self.run_guard([good, step])
            self.assertEqual(result.returncode, 1)
            self.assertNotIn("Traceback", result.stderr)

    def test_duplicate_command_is_rejected_even_if_another_step_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "build.yml"
            path.write_text("env: {BOARD_TEST_STEP_TIMEOUT_MINUTES: 3}\n"
                            "jobs:\n  validate:\n    steps:\n"
                            "      - run: pytest\n        run: echo ok\n"
                            "      - run: pytest\n        timeout-minutes: '" + REFERENCE + "'\n")
            result = subprocess.run([sys.executable, str(CHECKER), str(path)],
                                    capture_output=True, text=True, timeout=10, check=False)
            self.assertEqual(result.returncode, 1)

    def test_named_override_and_stable_order_without_raw_commands(self):
        key = "BOARD_TEST_STEP_TIMEOUT_MINUTES"
        step = {"run": "pytest private-marker", "timeout-minutes": REFERENCE}
        jobs = {"z": {"env": {key: 0}, "steps": [step]},
                "a": {"steps": [step | {"env": {key: False}}]},
                "reuse": {"uses": "./workflow.yml"}}
        workflow = {"env": {key: 3}, "jobs": jobs}
        errors = timeout_errors(workflow)
        self.assertEqual(errors, timeout_errors(workflow | {"jobs": dict(reversed(jobs.items()))}))
        self.assertEqual([e.split(" / ")[0] for e in errors], ["a", "z"])
        self.assertNotIn("private-marker", str(errors))
        self.assertNotIn("private-marker", self.run_guard([{"run": "pytest private-marker"}]).stderr)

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
