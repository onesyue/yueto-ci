"""Offline entry points and compatibility with existing workflow consumers."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def load(script):
    spec = importlib.util.spec_from_file_location(script, SCRIPTS / f"{script}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", sys.path.copy()):
        spec.loader.exec_module(module)
    return module


PRECHECK = load("admission-precheck")
FAILURES = load("ci_check_failures")
BOARD = load("board-validation-output")


class OfflineDiagnostics(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def report(self, script, *args, status, log=""):
        output = self.root / "output"
        env = dict(os.environ, GITHUB_ACTIONS="true", GITHUB_OUTPUT=str(output), GITHUB_STEP_SUMMARY=str(output))
        result = subprocess.run(
            [sys.executable, SCRIPTS / f"{script}.py", "--json", *args],
            env=env, capture_output=True, text=True, input=log, timeout=15, check=False,
        )
        self.assertEqual(result.returncode, status, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertFalse(output.exists())
        self.assertEqual(len(result.stdout.splitlines()), 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["exit_code"], status)
        self.assertTrue(report["hint"])
        return report

    def test_admission_cli_invalid_history_and_rejection(self):
        git = ["git", "-C", self.root]
        subprocess.run([*git, "init", "-q", "-b", "master"], check=True)
        subprocess.run([*git, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                        "commit", "--no-gpg-sign", "--allow-empty", "-qm", "fixture"], check=True)
        base = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        for head, status, code in (("HEAD", 2, "invalid_revision"), ("f" * 40, 2, "history_unavailable"),
                                   (base, 1, "signed_branch_required")):
            with self.subTest(head=head):
                result = self.report("admission-precheck", "--repo", "yueops", "--source", self.root,
                                     "--base", base, "--head", head, status=status)
                self.assertEqual(result["reason_code"], code)

    def test_admission_acceptance_and_skip_precedence(self):
        sha = "a" * 40
        with (patch.object(PRECHECK.support, "git"),
              patch.object(PRECHECK.support, "tree_inputs", return_value={}),
              patch.object(PRECHECK.support.source_evidence, "optional", return_value=None) as evidence,
              patch.object(PRECHECK.support, "admit_signed_default_branch") as signed,
              patch.object(PRECHECK.policy_history, "skip_blob_precheck", return_value=[]) as skips):
            summary = PRECHECK.precheck_summary(self.root, sha, sha)
            self.assertEqual((summary["status"], summary["reason_code"]), ("accepted", "signed_default_branch"))
            signed.side_effect = ValueError("unsigned")
            skips.return_value = ["first  reason", "second"]
            self.assertEqual(PRECHECK.precheck_summary(self.root, sha, sha)["reason_code"], "skip_baseline_rejected")
            self.assertEqual(PRECHECK.precheck(self.root, sha, sha),
                             (False, "skip baseline rejects the head: first  reason second"))
            skips.return_value = []
            evidence.return_value = {"baseline": {
                "schema": 1, "status": "HISTORICAL_SKIPS_NOT_PASSES", "inputs_sha256": "a" * 64,
                "context": {"platform": "linux", "uid": 1001}, "cases": {}, "collection_skips": {},
            }}
            bound = PRECHECK.precheck_summary(self.root, sha, sha)
            self.assertEqual((bound["exit_code"], bound["reason_code"]), (0, "source_inputs_bound"))
            self.assertIn("runtime admission", bound["hint"])
            evidence.return_value = {}
            missing = PRECHECK.precheck_summary(self.root, sha, sha)
            self.assertEqual((missing["exit_code"], missing["reason_code"]), (2, "missing_required_key"))

    def test_offline_board_result_and_phase_failure(self):
        path = self.root / "result"
        args = ("e2e", "--frontend-phase", "test", "--result", path, "--status")
        failed = self.report("board-validation-output", *args, "19", status=19)
        self.assertEqual(failed["reason_code"], "phase_failed")
        path.write_bytes(b"visual=compared\n")
        success = self.report("board-validation-output", *args, "0", status=0)
        self.assertEqual(success["result"], {"visual": "compared"})
        path.write_bytes(b"visual=compared")
        truncated = self.report("board-validation-output", *args, "19", status=19)
        self.assertEqual(truncated["reason_code"], "truncated_result")

    def test_board_missing_duplicate_unknown_binary_and_symlink(self):
        path = self.root / "result"
        for content, code in (
            (None, "missing_result"), (b"", "truncated_result"), (b"layout=work", "truncated_result"),
            (b"layout=workspace\n" * 2, "invalid_result"), (b"other=private\n", "invalid_result"),
            (b"\xff", "invalid_result"), (b"layout=workspace\n" + b"x" * 300, "invalid_result"),
        ):
            with self.subTest(content=content):
                if content is not None:
                    path.write_bytes(content)
                summary = BOARD.phase_summary(path, "frontends", "prepare", 0)
                self.assertEqual((summary["exit_code"], summary["reason_code"], summary["result"]), (2, code, {}))
                self.assertNotIn("private", json.dumps(summary))
        link = self.root / "link"
        link.symlink_to(path)
        self.assertEqual(BOARD.phase_summary(link, "frontends", "prepare", 0)["reason_code"], "unreadable_result")

    def test_board_abbreviated_json_flag_cannot_trigger_execution(self):
        argv = ["board-validation-output", "--j", "frontends", str(self.root), str(self.root), str(self.root),
                "--frontend-phase", "prepare"]
        with (patch.object(sys, "argv", argv), patch.object(sys, "stderr"),
              patch.object(BOARD.subprocess, "run") as run, self.assertRaises(SystemExit) as error):
            BOARD.main()
        self.assertEqual(error.exception.code, 2)
        run.assert_not_called()

    def test_duplicate_and_reordered_shards_keep_stable_ids_without_messages(self):
        node = "tests/test_x.py::test_z[UTCZ value - b]"
        logs = [
            f"2026-12-19T11:23:45.000Z \x1b[31mFAILED\x1b[0m {node} - private",
            "ERROR tests/test_a.py::test_a - private 2026-12-19T11:23:45Z message",
            f"ERROR {node} - another private message",
            f"FAILED {node} - ",
            "--- FAIL: TestExample (0.15s)", "--- FAIL: TestExample (0.42s)",
            "FAIL\texample/package\t1.123s", "FAIL\texample/package\t3.1s",
            "job\tstep\t2026-12-19T11:23:45Z internal/main.go:3:4: private", "internal/main.go:3:4: different",
        ]
        forward = "\n".join(logs)
        result = self.report("ci_check_failures", "--repo", "yueboard", status=1, log=forward)
        self.assertEqual(result, FAILURES.failure_summary("\n".join(reversed(logs)), "yueboard"))
        self.assertEqual(result["count"], 5)
        self.assertNotIn("private", json.dumps(result))
        self.assertTrue(all(row["hint"] for row in result["failures"]))
        self.assertEqual({row["reason_code"] for row in result["failures"]},
                         {"pytest_failure", "go_test_failed", "go_package_failed", "go_diagnostic"})
        self.assertEqual(FAILURES.node_ids(forward), [node, "tests/test_a.py::test_a"])
        self.assertEqual(FAILURES.failure_summary(forward)["count"], 2)

    def test_truncated_records_keep_complete_nodes_even_without_final_newline(self):
        partial = "FAILED tests/\nERROR tests/test_foo.py::\nFAILED tests/test_a.py::test_b[incomplete"
        report = self.report("ci_check_failures", status=2, log=partial)
        self.assertEqual((report["reason_code"], report["failures"]), ("incomplete_log", []))
        valid = "tests/test_x.py::test_real"
        mixed = partial + "\nFAILED " + valid
        self.assertEqual(FAILURES.node_ids(mixed), [valid])
        self.assertEqual(FAILURES.failure_summary(mixed)["reason_code"], "incomplete_log")
        self.assertEqual(FAILURES.failure_summary("--- FAIL: ", "yue-node")["exit_code"], 2)
        self.assertEqual(FAILURES.failure_summary("")["reason_code"], "no_failures_found")

    def test_long_non_diagnostic_go_log_line(self):
        text = "x" * 100_000 + "\ninternal/handler.go:9:12: lint"
        report = self.report("ci_check_failures", "--repo", "yue-node", status=1, log=text)
        self.assertEqual([item["id"] for item in report["failures"]], ["internal/handler.go:9:12"])
