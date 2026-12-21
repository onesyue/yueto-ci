"""Exercise the workflow adapter with a synthetic phase and an isolated output."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ADAPTER = Path(__file__).resolve().parents[1] / "scripts/board-validation-output.py"


class PhaseResultTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.output = self.root / "output"
        self.output.write_bytes(b"prior=ok\n")
        (self.root / "scripts").mkdir()
        (self.root / "scripts/board-validation.sh").write_text(
            'test -z "$GITHUB_OUTPUT" || exit 99\n'
            "echo '{\"private-marker\":'\necho layout=workspace\n"
            'payload="$3/payload"\n'
            'while [ "$1" != --result ]; do shift; done\n'
            'if [ -f "$payload" ]; then cp "$payload" "$2"; fi\n'
            'exit "$PHASE_STATUS"\n'
        )

    def run_phase(self, payload, status, role, phase, diagnostics):
        fixture = self.root / "payload"
        if payload is None:
            fixture.unlink(missing_ok=True)
        else:
            fixture.write_bytes(payload)
        result = subprocess.run(
            [
                sys.executable,
                ADAPTER,
                role,
                self.root,
                self.root,
                self.root,
                "--frontend-phase",
                phase,
                *(["--diagnostics-json"] if diagnostics else []),
            ],
            env={
                **os.environ,
                "GITHUB_OUTPUT": str(self.output),
                "PHASE_STATUS": str(status),
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertNotIn(str(self.root), result.stderr + result.stdout)
        self.assertNotIn("private-marker", result.stderr)
        return result

    def invoke(self, payload, status=0, role="frontends", phase="prepare"):
        result = self.run_phase(payload, status, role, phase, diagnostics=True)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private-marker", result.stdout)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["exit_code"], result.returncode)
        self.assertEqual((report["role"], report["phase"]), (role, phase))
        return report

    def test_partial_results_do_not_publish_a_prefix(self):
        for payload, reason in (
            (None, "missing_result"),
            (b"", "empty_result"),
            (b"layout=wor", "truncated_result"),
            (b"layout=workspace", "truncated_result"),
            (b"layout=work\n", "truncated_result"),
            (b"layout=workspace\n" * 2, "extra_line"),
            (b"layout=workspace\n" + b"x" * 256, "oversized_result"),
        ):
            with self.subTest(reason=reason, payload=payload):
                report = self.invoke(payload)
                self.assertEqual(
                    (report["exit_code"], report["status"]), (2, "invalid_result")
                )
                self.assertEqual(report["reason"], reason)
                self.assertIsNone(report["result"])
                self.assertEqual(self.output.read_bytes(), b"prior=ok\n")

    def test_json_lines_are_never_workflow_markers(self):
        for payload, reason, line in (
            (b'{"private-marker":\n', "malformed_json", 1),
            (b'visual=compared\n  {"private-marker":\xff}', "malformed_json", 2),
            (b'{"visual":"compared"}\n', "unexpected_result", 1),
        ):
            with self.subTest(payload=payload):
                report = self.invoke(payload, 17, "e2e", "test")
                self.assertEqual(
                    (report["status"], report["exit_code"]), ("invalid_result", 17)
                )
                self.assertEqual((report["reason"], report["line"]), (reason, line))
                self.assertEqual(self.output.read_bytes(), b"prior=ok\n")

    def test_error_identifies_phase_and_child_status_without_payload(self):
        result = self.run_phase(
            b'{"private-marker":', 19, "frontends", "prepare", diagnostics=False
        )
        self.assertEqual(result.returncode, 19)
        for fragment in ("frontends/prepare", "malformed_json", "19"):
            self.assertIn(fragment, result.stderr)

    def test_stdout_is_irrelevant_even_when_the_phase_needs_no_marker(self):
        self.assertEqual(self.invoke(None, phase="lint")["status"], "passed")
        self.assertEqual(self.invoke(None, 9)["status"], "failed")
        self.assertEqual(self.output.read_bytes(), b"prior=ok\n")

    def test_marker_preceding_a_failed_comparison_is_still_published(self):
        report = self.invoke(b"visual=compared\n", 12, "e2e", "test")
        self.assertEqual((report["status"], report["exit_code"]), ("failed", 12))
        self.assertEqual(self.output.read_bytes(), b"prior=ok\nvisual=compared\n")

    def test_output_write_failure_is_distinct_from_phase_failure(self):
        self.output = self.root
        report = self.invoke(b"layout=workspace\n")
        self.assertEqual((report["status"], report["exit_code"]), ("io_error", 2))
        self.assertEqual(report["reason"], "write_output")
        self.assertEqual(report["phase_exit_code"], 0)


if __name__ == "__main__":
    unittest.main()
