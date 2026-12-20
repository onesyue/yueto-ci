"""Failure line accounting must not turn unparsed logs into test identities."""

import contextlib
import io
import json
import unittest
from unittest.mock import patch

from scripts import ci_check_failures as failures


class FailureDiagnostics(unittest.TestCase):
    def diagnose(self, log, code):
        output = io.StringIO()
        errors = io.StringIO()
        with (
            patch("sys.stdin", io.StringIO(log)),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(failures.main(["--diagnostics-json"]), code)
        self.assertEqual(errors.getvalue(), "")
        self.assertNotIn("private-marker", output.getvalue())
        self.assertNotIn("tests/", output.getvalue())
        return json.loads(output.getvalue())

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
