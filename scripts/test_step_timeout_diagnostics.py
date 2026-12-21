"""Exercise the timeout guard through its CLI with synthetic workflows."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

GUARD = Path(__file__).with_name("check_step_timeouts.py")
VARIABLE = "TEST_STEP_TIMEOUT_MINUTES"
REFERENCE = "${{ fromJSON(env.TEST_STEP_TIMEOUT_MINUTES) }}"


class TimeoutDiagnosticsTests(unittest.TestCase):
    def run_guard(self, *args):
        bounded_seconds = 10
        return subprocess.run(
            [sys.executable, str(GUARD), *args],
            capture_output=True,
            check=False,
            text=True,
            timeout=bounded_seconds,
        )

    def check(self, steps, *, errors, env=None, checked=None, **job):
        workflow = {
            "env": {VARIABLE: 5} if env is None else env,
            "jobs": {"ci": {"steps": steps, **job}},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "workflow.yml"
            path.write_text(json.dumps(workflow), encoding="utf-8")
            default = self.run_guard(path)
            report = self.run_guard("--json", path)
        self.assertEqual(default.returncode, int(bool(errors)))
        self.assertEqual((report.returncode, report.stderr), (default.returncode, ""))
        self.assertEqual(default.stdout, "")
        data = json.loads(report.stdout)
        self.assertEqual(
            data,
            {
                "ok": not errors,
                "checked": len(steps) if checked is None else checked,
                "errors": default.stderr.splitlines(),
            },
        )
        self.assertEqual(len(data["errors"]), errors)
        self.assertNotIn("private-value", report.stdout + default.stderr)
        return data["errors"]

    def test_missing_zero_and_excessive_beside_a_valid_step(self):
        steps = [
            {"run": "pytest", "timeout-minutes": REFERENCE},
            {"name": "Missing", "run": "python3 -m unittest tests.test_build"},
            {
                "id": "zero",
                "run": "python -m unittest -v private-value",
                "timeout-minutes": 0,
            },
            {"run": "go \\\n  test ./...", "timeout-minutes": 361},
        ]
        errors = self.check(steps, errors=3)
        self.assertEqual(
            [error.split(":")[0] for error in errors],
            ["ci / Missing", "ci / zero", "ci / step 4"],
        )
        self.assertIn("缺少", errors[0])
        for error in errors[1:]:
            self.assertIn("1-360", error)

    def test_all_named_limits_are_checked_before_job_comparison(self):
        steps = [
            {
                "run": "python3 -m unittest",
                "timeout-minutes": REFERENCE,
                "env": {VARIABLE: n},
            }
            for n in (0, 361, 10, 9)
        ]
        errors = self.check(steps, errors=3, **{"timeout-minutes": 10})
        self.assertTrue(all(VARIABLE in error for error in errors))
        self.assertIn("below job", errors[2])

    def test_named_limits_include_one_and_360(self):
        steps = [
            {"run": "python3 -m unittest -q", "timeout-minutes": REFERENCE},
            {
                "run": "npm run build",
                "timeout-minutes": REFERENCE,
                "env": {VARIABLE: "360"},
            },
        ]
        self.check(steps, errors=0, env={VARIABLE: "1"})

    def test_module_flag_requires_a_python_interpreter(self):
        steps = [
            {"run": "git commit -m unittest"},
            {"run": "# python -m unittest\npython scripts/unittest.py"},
            {
                "run": '".venv/bin/python3.13" -B -m unittest',
                "timeout-minutes": REFERENCE,
            },
        ]
        self.check(steps, errors=0, checked=1)

    def test_undefined_reference_and_literal_cannot_replace_a_named_budget(self):
        steps = [
            {"run": "pytest", "timeout-minutes": REFERENCE},
            {"uses": "docker/build-push-action@v6", "timeout-minutes": 10},
            {"run": "pytest", "timeout-minutes": "private-value"},
        ]
        errors = self.check(steps, errors=3, env={})
        self.assertIn(VARIABLE, errors[0])
        self.assertIn("未定义", errors[0])
        self.assertEqual(errors[1].split(": ")[1], errors[2].split(": ")[1])

    def test_json_argument_errors_are_one_document(self):
        for option in ("--help", "--bad=private-value"):
            with self.subTest(option=option):
                result = self.run_guard("--json", option)
                self.assertEqual((result.returncode, result.stderr), (2, ""))
                self.assertNotIn("private-value", result.stdout)
                data = json.loads(result.stdout)
                self.assertEqual((data["ok"], data["checked"]), (False, 0))
                self.assertTrue(data["errors"])

    def test_sensitive_budget_name_is_not_printed(self):
        variable = "API_TOKEN_STEP_TIMEOUT_MINUTES"
        step = {
            "run": "go test",
            "timeout-minutes": REFERENCE.replace(VARIABLE, variable),
        }
        errors = self.check([step], errors=1, env={variable: 0})
        self.assertNotIn(variable, errors[0])


if __name__ == "__main__":
    unittest.main()
