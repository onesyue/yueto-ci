"""Exercise the diagnostics with local logs and workflows, without gh or a runner."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
CLUSTERS = "ci-failure-clusters.py"
TIMEOUTS = "check_step_timeouts.py"
VARIABLE = "BOARD_TEST_STEP_TIMEOUT_MINUTES"
REFERENCE = "${{ fromJSON(env.BOARD_TEST_STEP_TIMEOUT_MINUTES) }}"
NODE = "tests/test_board.py::test_layout[small screen]"


class DiagnosticsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def cli(self, script, *args, stdin=b"", status=0):
        result = subprocess.run(
            [sys.executable, SCRIPTS / script, *args],
            cwd=self.root,
            input=stdin,
            capture_output=True,
            timeout=10,
            check=False,
            env={**os.environ, "PATH": ""},
        )
        self.assertEqual(result.returncode, status, result.stderr)
        return result

    def test_offline_clusters_are_stable_and_count_each_log_once(self):
        first = self.root / "a.log"
        second = self.root / "b.log"
        first.write_text(
            f"job\tstep\t2026-12-01T00:00:00Z \x1b[31mFAILED {NODE}\x1b[0m - mismatch\n"
            f"FAILED {NODE} - duplicate\n"
            "FAILED tests/test_b.py::test_b - token=private\n"
            "ERROR tests/test_a.py::test_a\n"
        )
        second.write_text(f"FAILED {NODE} - other\n")
        result = self.cli(CLUSTERS, "--json", "--log", first, "--log", second)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(result.stdout, self.cli(CLUSTERS, "--json", "--log", second, "--log", first).stdout)
        self.assertNotIn(b"private", result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["stats"]["runs"], 2)
        top, a, b = report["clusters"]
        self.assertEqual((top["id"], top["count"], top["reason"]), (NODE, 2, "mismatch"))
        self.assertEqual((a["id"], b["id"]), ("tests/test_a.py::test_a", "tests/test_b.py::test_b"))
        self.assertEqual(b["reason"], "redacted")
        self.assertTrue(top["hint"])

    def test_truncated_summary_keeps_complete_nodes_and_discards_partial_ids(self):
        data = (
            f"FAILED {NODE}\nFAILED tests/test_board.py::\nFAILED tests/test_board.py::test_x[unfinished"
        ).encode() + b"\xe2\x82"
        report = json.loads(self.cli(CLUSTERS, "--json", stdin=data).stdout)
        self.assertEqual([row["id"] for row in report["clusters"]], [NODE])
        self.assertEqual(report["stats"]["incomplete_logs"], 1)
        self.assertTrue(report["hints"])
        for data in (b"", b"no summary\n", b"FAILED tests/test_bo"):
            report = json.loads(self.cli(CLUSTERS, "--json", stdin=data).stdout)
            self.assertEqual(report["clusters"], [])
            self.assertEqual(report["stats"]["jobs_without_node_ids"], 1)
            self.assertTrue(report["hints"])

    def test_unreadable_log_is_an_offline_input_error(self):
        result = self.cli(CLUSTERS, "--json", "--log", "missing.log", status=2)
        self.assertTrue(json.loads(result.stdout)["hint"])
        self.assertNotIn(b"Traceback", result.stderr)

    def test_sensitive_parameters_and_reasons_do_not_escape_into_json(self):
        data = (
            b"FAILED tests/test_x.py::test_x[token=private] - got private\n"
            b"ERROR tests/test_y.py::test_y[https://private] - private\n"
        )
        result = self.cli(CLUSTERS, "--json", stdin=data)
        self.assertNotIn(b"private", result.stdout)
        self.assertEqual(len(json.loads(result.stdout)["clusters"]), 2)

    def workflow(self, steps, minutes: object = "12"):
        path = self.root / "build.yml"
        path.write_text(
            json.dumps(
                {
                    "env": {VARIABLE: minutes},
                    "jobs": {"validate": {"timeout-minutes": 30, "steps": steps}},
                }
            )
        )
        return path

    def test_board_budget_and_unknown_steps(self):
        path = self.workflow(
            [
                None,
                {"name": "Unknown"},
                {"uses": "example/setup@v1"},
                {"run": False},
                {
                    "name": "Board",
                    "run": "python scripts/board-validation-output.py frontends",
                    "timeout-minutes": REFERENCE,
                },
            ]
        )
        plain = self.cli(TIMEOUTS, path)
        self.assertEqual((plain.stdout, plain.stderr), (b"", b""))
        result = self.cli(TIMEOUTS, path, "--json")
        self.assertEqual(result.stderr, b"")
        report = json.loads(result.stdout)
        self.assertEqual((report["checked"], report["skipped"], report["errors"]), (1, 4, []))
        (step,) = report["steps"]
        self.assertEqual((step["job"], step["step"], step["variable"]), ("validate", "Board", VARIABLE))
        self.assertEqual((step["minutes"], step["job_minutes"]), (12, 30))

    def test_invalid_budgets_preserve_the_guard_exit_and_message(self):
        step = {"id": "race", "run": "go test -race ./...", "timeout-minutes": REFERENCE}
        for minutes in (0, -1, "0", "-3", None, True, "1.5"):
            with self.subTest(minutes=minutes):
                path = self.workflow([step], minutes)
                result = self.cli(TIMEOUTS, "--json", path, status=1)
                self.assertEqual(result.stderr, b"")
                (row,) = json.loads(result.stdout)["steps"]
                self.assertEqual(row["code"], "invalid_minutes")
                self.assertIsNone(row["minutes"])
                self.assertIn(VARIABLE, row["hint"])
        plain = self.cli(TIMEOUTS, self.workflow([step], 0), status=1)
        self.assertEqual(plain.stdout, b"")
        self.assertEqual(
            plain.stderr.decode(),
            f"validate / race: workflow env {VARIABLE} must be positive whole minutes\n",
        )

    def test_oversized_number_does_not_crash_json_or_change_the_text_guard(self):
        path = self.workflow([{"run": "pytest", "timeout-minutes": REFERENCE}], "9" * 5000)
        self.assertEqual(self.cli(TIMEOUTS, path).stderr, b"")
        result = self.cli(TIMEOUTS, "--json", path, status=1)
        self.assertEqual(json.loads(result.stdout)["steps"][0]["code"], "invalid_minutes")

    def test_missing_and_literal_budgets_and_no_recognized_steps(self):
        path = self.workflow([{"run": "pytest"}, {"run": "npm test", "timeout-minutes": -3}])
        report = json.loads(self.cli(TIMEOUTS, "--json", path, status=1).stdout)
        self.assertEqual([s["code"] for s in report["steps"]], ["missing_timeout", "invalid_reference"])
        self.assertTrue(all(s["hint"] for s in report["steps"]))
        path = self.workflow([{"uses": "example/unknown@v1"}])
        report = json.loads(self.cli(TIMEOUTS, "--json", path, status=1).stdout)
        self.assertEqual(report["errors"], ["no test or build steps found"])
        self.assertTrue(report["hints"])

    def test_job_budget_hint_is_advisory_and_json_does_not_print_commands(self):
        path = self.workflow([{"run": "pytest -k private", "timeout-minutes": REFERENCE}], 30)
        result = self.cli(TIMEOUTS, "--json", path)
        self.assertNotIn(b"private", result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["errors"], [])
        self.assertIn("job timeout", report["steps"][0]["hint"])
