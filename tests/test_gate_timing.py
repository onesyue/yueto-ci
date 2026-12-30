"""Exercise the policy profiler with real child processes and saved records."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROFILER = ROOT / "scripts/gate_timing.py"


class TimingSummaryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "records.jsonl"

    def summary(self, *args):
        return subprocess.run(
            [sys.executable, PROFILER, "summary", self.path, *args],
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )

    def test_budget_is_strict_and_independent_of_top(self):
        records = [
            {"kind": "module", "name": name, "duration_seconds": duration, "exit_code": 0}
            for name, duration in (("z", 3), ("a", 3), ("exact", 2), ("short", 1))
        ]
        self.path.write_text("".join(json.dumps(row) + "\n" for row in records))
        args = ("--top", "1", "--budget-seconds", "2")
        result = self.summary(*args, "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["slowest"], [records[1]])
        self.assertEqual(report["warnings"], [records[1], records[0]])
        self.assertEqual(result.stderr.count("warning:"), 2)
        self.assertNotIn("exact", result.stderr)
        text = self.summary(*args)
        self.assertIn("Slowest checks:", text.stdout)
        self.assertIn("module a", text.stdout)
        self.assertNotIn("module z", text.stdout)

    def test_malformed_lines_do_not_hide_following_records(self):
        row = {"kind": "step", "name": "first", "exit_code": 0, "duration_seconds": 0}
        invalid = [b"{", b"[]", b"null", b"\xff", b"[" * 2000, b"{}"]
        for key, values in (
            ("name", [" ", None, "line\nbreak", 12]),
            ("kind", ["unknown", []]),
            ("exit_code", [False, 0.1, "0", 256]),
            ("duration_seconds", [None, True, -1, "2", float("nan"), float("inf"), 10**400]),
        ):
            invalid.extend(json.dumps(row | {key: value}).encode() for value in values)
        last = row | {"name": "last", "duration_seconds": 2.5, "exit_code": 1}
        self.path.write_bytes(
            b"\n".join(
                [
                    json.dumps(row).encode(),
                    b"",
                    *invalid,
                    json.dumps(last | {"extra": "omit"}).encode(),
                ]
            )
        )
        result = self.summary("--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["records"], [row, last])
        self.assertEqual(report["malformed_records"], len(invalid))
        self.assertIn("malformed", result.stderr)
        self.assertEqual(report["slowest"][0], last)
        self.assertIsNone(report["elapsed_seconds"])

    def test_empty_input_and_bad_arguments(self):
        self.path.touch()
        self.assertEqual(json.loads(self.summary("--json").stdout)["slowest"], [])
        for flag, value in (
            ("--top", "0"),
            ("--budget-seconds", "-1"),
            ("--budget-seconds", "nan"),
            ("--budget-seconds", "inf"),
        ):
            with self.subTest(value=value):
                result = self.summary(flag, value)
                self.assertEqual(result.returncode, 2)
                self.assertIn(flag, result.stderr)
        self.path.unlink()
        self.assertEqual(self.summary().returncode, 2)


class TimingRunTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        scripts = self.root / "scripts"
        scripts.mkdir()
        for name in (
            "check-policy.sh",
            "lint-tool-versions.sh",
            "gate_timing.py",
            "run-policy-tests.py",
        ):
            shutil.copy2(ROOT / "scripts" / name, scripts)
        (scripts / "check_flag_manifest.py").write_text("print('flag output')\n")
        (scripts / "check_workflow_security.py").write_text("print('workflow security output')\n")
        (scripts / "check_step_timeouts.py").write_text("print('step timeouts output')\n")
        (self.root / "requirements-policy.txt").touch()
        workflows = self.root / ".github/workflows"
        workflows.mkdir(parents=True)
        (workflows / "policy-ci.yml").write_text("jobs: {policy: {steps: []}}\n")
        tests = self.root / "tests"
        tests.mkdir()
        (tests / "test_pass.py").write_text(
            "import unittest\nclass Pass(unittest.TestCase):\n    def test_ok(self): pass\n"
        )
        (self.root / "shellcheck").write_text("#!/bin/sh\nexit 0\n")
        (self.root / "actionlint").write_text(
            "#!/bin/bash\nsource scripts/lint-tool-versions.sh\n"
            'if [[ $1 == -version ]]; then echo "$ACTIONLINT_VERSION"; exit 0; fi\n'
            'echo "lint output"\nexit "${LINT_EXIT:-0}"\n'
        )
        (self.root / "python3").write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
        for name in ("shellcheck", "actionlint", "python3"):
            (self.root / name).chmod(0o755)
        self.env = dict(
            os.environ,
            PATH=str(self.root) + os.pathsep + os.environ["PATH"],
            TMPDIR=str(self.root),
            LINT_EXIT="0",
        )

    def invoke(self, *args):
        return subprocess.run(
            args,
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_runner_reports_missing_tools_before_discovery(self):
        self.env["PATH"] = str(self.root)
        result = self.invoke(sys.executable, "scripts/run-policy-tests.py", "--json")
        self.assertEqual(result.returncode, 2)
        self.assertIn("missing required executables", result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["exit_code"], 2)
        self.assertEqual(report["records"], [])

    def test_profile_preserves_exit_code_and_separates_output(self):
        self.env["LINT_EXIT"] = "7"
        path = self.root / "saved timing.jsonl"
        result = self.invoke(
            "scripts/check-policy.sh",
            "ci",
            "--json",
            "--timings",
            path,
            "--budget-seconds",
            "0",
            "--top",
            "2",
        )
        self.assertEqual(result.returncode, 7, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["exit_code"], 7)
        self.assertIn("flag output", result.stderr)
        self.assertIn("lint output", result.stderr)
        self.assertIn("warning:", result.stderr)
        rows = report["records"]
        self.assertEqual(
            [r["name"] for r in rows],
            [
                "toolchain",
                "flag-manifest",
                "workflow-security",
                "step-timeouts",
                "policy-tests",
                "python-syntax",
                "shell-syntax",
                "shellcheck",
                "actionlint",
                "test_pass",
            ],
        )
        self.assertEqual([r["exit_code"] for r in rows], [0] * 8 + [7, 0])
        self.assertTrue(all(0 <= r["duration_seconds"] <= report["elapsed_seconds"] for r in rows))
        self.assertEqual(len(report["slowest"]), 2)
        replay = self.invoke(sys.executable, PROFILER, "summary", path, "--json")
        self.assertEqual(json.loads(replay.stdout)["records"], rows)

    def test_module_failure_retains_sibling_and_stops_gate(self):
        (self.root / "tests/test_bad.py").write_text("raise ImportError('test fixture failed')\n")
        result = self.invoke("scripts/check-policy.sh", "ci", "--json")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("test fixture failed", result.stderr)
        records = json.loads(result.stdout)["records"]
        self.assertEqual(
            [(r["name"], r["exit_code"]) for r in records],
            [
                ("toolchain", 0),
                ("flag-manifest", 0),
                ("workflow-security", 0),
                ("step-timeouts", 0),
                ("policy-tests", 1),
                ("test_bad", 1),
                ("test_pass", 0),
            ],
        )

    def test_runner_warnings_and_existing_output_are_non_blocking(self):
        path = self.root / "existing.jsonl"
        path.write_text("keep\n")
        result = self.invoke(
            sys.executable,
            "scripts/run-policy-tests.py",
            "--json",
            "--timings",
            path,
            "--budget-seconds",
            "0",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["warnings"][0]["name"], "test_pass")
        self.assertEqual(report["exit_code"], 0)
        self.assertIn("could not save", result.stderr)
        self.assertEqual(path.read_text(), "keep\n")
