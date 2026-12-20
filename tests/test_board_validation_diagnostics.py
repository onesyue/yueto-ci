"""Exercise the board entry points without source checkouts, Docker or a database."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


class BoardDiagnostics(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.job = Path(directory.name)
        (self.job / "scripts").mkdir()
        self.output = self.job / "output"

    def invoke(self, script, *args, code):
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / script), "--diagnostics-json", *args],
            env={
                "PATH": os.environ["PATH"],
                "CI_CHECK_JOB": str(self.job),
                "GITHUB_OUTPUT": str(self.output),
            },
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, code)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private-marker", result.stdout)
        self.assertNotIn(str(self.job), result.stdout)
        summary = json.loads(result.stdout)
        self.assertEqual(summary["exit_code"], code)
        return summary

    def phase(self, command, code, role="frontends", phase="prepare"):
        (self.job / "scripts/board-validation.sh").write_text(
            'test -z "$GITHUB_OUTPUT" || exit 99\n'
            "echo private-marker\necho private-marker >&2\n"
            'while [ "$1" != --result ]; do shift; done\n' + command
        )
        return self.invoke(
            "board-validation-output.py",
            role,
            self.job,
            self.job,
            self.job,
            "--frontend-phase",
            phase,
            code=code,
        )

    def test_phase_keeps_only_allowed_result_and_hides_child_output(self):
        for role, phase, value in (
            ("frontends", "prepare", "layout=workspace"),
            ("e2e", "test", "visual=compared"),
        ):
            summary = self.phase(f'echo {value} > "$2"', 0, role, phase)
            self.assertEqual(summary["result"], value)
            self.assertEqual(summary["status"], "passed")
        self.assertEqual(self.output.read_text(), "layout=workspace\nvisual=compared\n")

    def test_invalid_missing_and_signalled_phases_preserve_status(self):
        for command, code, status in (
            ("exit 0", 2, "invalid_result"),
            ('printf "layout=work" > "$2"', 2, "invalid_result"),
            ('echo private-marker > "$2"; exit 17', 17, "invalid_result"),
            ("kill -TERM $$", 143, "failed"),
        ):
            summary = self.phase(command, code)
            self.assertEqual(summary["status"], status)
            self.assertIsNone(summary["result"])
        self.assertFalse(self.output.exists())

    def test_invalid_arguments_hide_the_supplied_value(self):
        summary = self.invoke("board-validation-output.py", "private-marker", code=2)
        self.assertEqual(summary["status"], "invalid_arguments")

    def test_role_reads_receipt_without_rerunning_or_exposing_it(self):
        receipt = self.job / "role-result.json"
        for code, validation, complete, status in (
            (0, 0, True, "passed"),
            (17, 17, True, "failed"),
            (2, 17, False, "incomplete"),
            (2, None, False, "incomplete"),
        ):
            data = {
                "role": "e2e",
                "source": "private-marker",
                "exit_code": code,
                "validation_exit_code": validation,
                "complete": complete,
                "infrastructure_errors": [] if complete else ["private-marker"],
            }
            receipt.write_text(json.dumps(data))
            summary = self.invoke("ci_check_board_role.py", code=code)
            self.assertEqual(summary["status"], status)
            self.assertEqual(summary["validation_exit_code"], validation)
            self.assertEqual(summary["infrastructure_error_count"], int(not complete))
            self.assertEqual(json.loads(receipt.read_text()), data)

    def test_missing_truncated_or_inconsistent_role_receipt(self):
        receipt = self.job / "role-result.json"
        valid = {
            "role": "quality",
            "complete": True,
            "exit_code": 0,
            "validation_exit_code": 0,
        }
        for body in (
            None,
            '{"role":"private-marker"',
            json.dumps(valid | {"role": "private-marker"}),
            json.dumps(valid | {"exit_code": False}),
            json.dumps(valid | {"complete": False}),
            json.dumps(valid | {"validation_exit_code": 17}),
            json.dumps(valid | {"infrastructure_errors": ["private-marker"]}),
        ):
            if body is not None:
                receipt.write_text(body)
            summary = self.invoke("ci_check_board_role.py", code=2)
            self.assertEqual(summary["status"], "invalid_receipt")
