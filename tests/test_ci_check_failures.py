"""Failure line accounting must not turn unparsed logs into test identities."""

import contextlib
import io
import json
import unittest
from unittest.mock import patch

from scripts import ci_check_failures as failures


class FailureDiagnostics(unittest.TestCase):
    def diagnose(self, log, code, flag="--diagnostics-json"):
        output = io.StringIO()
        errors = io.StringIO()
        with (
            patch("sys.stdin", io.StringIO(log)),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(failures.main([flag]), code)
        self.assertEqual(errors.getvalue(), "")
        self.assertNotIn("private-marker", output.getvalue())
        self.assertNotIn("tests/", output.getvalue())
        return json.loads(output.getvalue())

    def test_both_json_modes_reject_incomplete_logs_without_inventing_nodes(self):
        for flag in ("--json", "--diagnostics-json"):
            for log in ("Log was truncated", "FAILED tests/private-marker.py::",
                        "=== 2 failed, 1 passed in 0.1s ===", "10 passed, 1 error in 1s",
                        "=== 1 warning, 1 error in 0.2s ===", "1 deselected, 1 error in 0.2s"):
                with self.subTest(flag=flag, log=log):
                    result = self.diagnose(log, 1, flag)
                    self.assertEqual((result["count"], result["status"]), (0, "incomplete"))
                    self.assertEqual(result.get("node_hashes", []), [])
            complete = "FAILED tests/private-marker.py::test_one\n1 failed in 0.2s"
            self.assertEqual(self.diagnose(complete, 1, flag)["status"], "completed")
            partial = self.diagnose(complete + "\n2 failed, 1 passed", 1, flag)
            self.assertEqual((partial["status"], partial["count"]), ("incomplete", 1))
            repeated = "FAILED tests/x.py::test_a\n" * 2 + "2 failed in 0.2s"
            self.assertEqual(self.diagnose(repeated, 1, flag)["status"], "incomplete")
            two_phases = "FAILED tests/x.py::test_a\nERROR tests/x.py::test_a\n1 failed, 1 error"
            self.assertEqual(self.diagnose(two_phases, 1, flag)["status"], "completed")
            self.assertEqual(self.diagnose("1 passed, 0 failed", 0, flag)["status"], "completed")

    def test_mixed_log_deduplicates_complete_nodes_and_accounts_for_gaps(self):
        node = "tests/with spaces/test_case.py::test_x[private-marker - [1]]"
        log = "\r\n".join(
            [
                "XFAILED tests/ignore.py",
                f"step\t2026-12-01T12:00:00Z \x1b[31mFAILED\x1b[0m {node} - reason...",
                "ERROR tests/a.py::test_x[private-marker",
                "FAILED tests/b.py::test_y…",
                f"ERROR {node}",
                "ERROR: private-marker",
                "FAILED unrecognized private-marker",
                "ERROR tests/collection.py",
            ]
        )
        summary = self.diagnose(log, 1)
        self.assertEqual(summary["count"], 2)
        self.assertEqual(summary["failure_lines"], 3)
        self.assertEqual(summary["truncated_lines"], 2)
        self.assertEqual(summary["unknown_lines"], 2)
        self.assertEqual(summary["status"], "incomplete")
        self.assertEqual(failures.node_ids(log), [node, "tests/collection.py"])

    def test_truncated_selectors_and_unknown_lines_never_fabricate_ids(self):
        for line in (
            "FAILED tests/a.py::test_x::",
            "ERROR tests/b.py::test_y…[0]",
            "FAILED tests/c.py::test_z\x1b[3",
            "FAILED tests/c.py::test_z\x1b",
            "FAILED tests/d.py::test_a -not-a-reason",
            "FAILED private-marker",
            "unrecognized tool failed",
            "Log has been truncated",
        ):
            with self.subTest(line=line):
                self.assertEqual(failures.failure_ids(line, "yueboard"), [])
                summary = self.diagnose(line, 1)
                self.assertEqual(summary["count"], 0)
                self.assertEqual(
                    summary["unknown_lines"] + summary["truncated_lines"], 1
                )

    def test_empty_and_complete_logs(self):
        self.assertEqual(
            self.diagnose("no failures\n10 passed, 0 failed\n", 0)["count"], 0
        )
        self.assertEqual(
            self.diagnose("--- FAIL: TestBoundary (0.01s)", 1)["unknown_lines"], 1
        )
        summary = self.diagnose("FAILED tests/x.py::test_case", 1)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["count"], 1)
        self.assertEqual(summary["unknown_lines"] + summary["truncated_lines"], 0)
