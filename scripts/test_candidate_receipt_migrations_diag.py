"""Offline CLI checks for the candidate, migration and Board diagnostics."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ARTIFACT = "candidate-artifact"
RECEIPT = "candidate-receipt"
MIGRATIONS = "changed-migrations"
BOARD = "board-validation-output"
SQL = "telegram-bot/yue/migrations"


class DiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = dict(os.environ, CANDIDATE_SERVICE="web", CANDIDATE_REPOSITORY="onesyue/web",
                        CANDIDATE_SOURCE_SHA="a" * 40, GITHUB_SHA="b" * 40, GITHUB_RUN_ID="9",
                        GITHUB_RUN_ATTEMPT="2", CANDIDATE_DIGEST="sha256:" + "c" * 64,
                        CANDIDATE_BUILT_ATTEMPT="", GITHUB_OUTPUT=str(self.root / "output"))
        self.path = self.root / "private-input.json"
        self.select = ("select", "--family", "candidate", "--service", "web", "--run-id", "9",
                       "--run-attempt", "2", "--artifacts", self.path)

    def cli(self, script, *args):
        return subprocess.run([sys.executable, SCRIPTS / f"{script}.py", *args],
                              cwd=self.root, env=self.env, capture_output=True, check=False, timeout=10)

    def diagnostic(self, script, stage, code, *args):
        result = self.cli(script, *args, "--json")
        self.assertEqual(result.returncode, code, result)
        self.assertEqual(result.stderr, b"")
        self.assertNotIn(b"private-input", result.stdout)
        self.assertNotIn(str(self.root).encode(), result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["check"], script)
        self.assertEqual(report["stage"], stage)
        self.assertIs(report["ok"], code == 0)
        self.assertEqual(report["exit_code"], code)
        self.assertIsInstance(report["details"], dict)
        if code:
            self.assertTrue(report["details"]["error"])
        return report["details"]

    def test_argument_errors_are_json_and_do_not_echo_input(self):
        for script in (ARTIFACT, RECEIPT, MIGRATIONS, BOARD):
            with self.subTest(script=script):
                self.diagnostic(script, "arguments", 2, "--private-input")

    def test_local_json_input_errors(self):
        for script, args in ((ARTIFACT, self.select), (RECEIPT, ("read", self.path))):
            with self.subTest(script=script):
                self.diagnostic(script, args[0], 1, *args)
                for data in (b"", b'{"private-input":', b"\xff", b"null", b"[" * 1100):
                    self.path.write_bytes(data)
                    self.diagnostic(script, args[0], 1, *args)
                    default = self.cli(script, *args)
                    self.assertEqual((default.returncode, default.stdout), (1, b""))
                    self.assertNotIn(b"Traceback", default.stderr)
                self.path.unlink()

    def test_artifact_select_and_default_output(self):
        name = "candidate-9-1-web"
        self.path.write_text(json.dumps({"artifacts": [
            {"name": "unrelated"},
            {"name": "notes\nextra", "expired": False},
            {"name": "candidate-9-2-web", "expired": True},
            {"name": name, "expired": False},
        ]}))
        details = self.diagnostic(ARTIFACT, "select", 0, *self.select)
        self.assertEqual((details["built_attempt"], details["name"]), ("1", name))
        self.assertEqual(self.cli(ARTIFACT, *self.select).stdout,
                         b"built_attempt=1\nname=candidate-9-1-web\n")
        self.path.rename(self.root / "other")
        self.path.symlink_to(self.root / "other")
        self.diagnostic(ARTIFACT, "select", 1, *self.select)

    def test_artifact_invalid_expiration_and_duplicates(self):
        for fields in ('', ',"expired":"false"', ',"expired":0', ',"expired":true,"expired":false',
                       ',"expired":false,"size":NaN'):
            with self.subTest(fields=fields):
                self.path.write_text('[{"name":"candidate-9-2-web"' + fields + '}]')
                self.diagnostic(ARTIFACT, "select", 1, *self.select)
        self.path.write_text(json.dumps([{"name": "candidate-9-2-web", "expired": False}] * 2))
        self.diagnostic(ARTIFACT, "select", 1, *self.select)

    def test_paginated_admission_without_network(self):
        gh = self.root / "gh"
        gh.write_text("#!/bin/sh\n" + "\n".join(
            f"""echo '[{{"name":"ops-admission-9-{attempt}","expired":false}}]'"""
            for attempt in (1, 2, 3)))
        gh.chmod(0o755)
        self.env["PATH"] = str(self.root)
        args = ("select", "--family", "admission", "--run-id", "9", "--run-attempt", "2")
        result = self.cli(ARTIFACT, "--json", *args)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(json.loads(result.stdout)["details"]["name"], "ops-admission-9-2")
        gh.write_text("#!/bin/sh\necho '[private-input'\n")
        self.diagnostic(ARTIFACT, "select", 1, *args)

    def test_receipt_exclusive_write_and_admitted_read(self):
        self.diagnostic(RECEIPT, "write", 0, "write", self.path)
        original = self.path.read_bytes()
        self.diagnostic(RECEIPT, "write", 1, "write", self.path)
        self.assertEqual(self.path.read_bytes(), original)
        self.env.update(GITHUB_RUN_ATTEMPT="3", CANDIDATE_BUILT_ATTEMPT="2")
        details = self.diagnostic(RECEIPT, "read", 0, "read", self.path)
        self.assertEqual(details["built_attempt"], "2")
        self.assertEqual(self.cli(RECEIPT, "read", self.path).stdout,
                         f"digest={self.env['CANDIDATE_DIGEST']}\n".encode())
        self.env["CANDIDATE_BUILT_ATTEMPT"] = "1"
        self.diagnostic(RECEIPT, "read", 1, "read", self.path)

    def test_receipt_ambiguous_identity_and_symlink(self):
        result = self.cli(RECEIPT, "write", self.path)
        self.assertEqual((result.returncode, result.stdout), (0, b""))
        original = self.path.read_text()
        for body in ('{"digest":"private-input",' + original[1:],
                     json.dumps({**json.loads(original), "schema": True})):
            self.path.write_text(body)
            self.diagnostic(RECEIPT, "read", 1, "read", self.path)
        self.path.write_text(original)
        link = self.root / "link"
        link.symlink_to(self.path)
        self.diagnostic(RECEIPT, "read", 1, "read", link)

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=self.root, text=True, timeout=10).strip()

    def baseline(self):
        self.git("init", "-q")
        self.git("commit", "-qm", "base", "--allow-empty")
        return ("--base", self.git("rev-parse", "HEAD"))

    def test_migration_empty_range_requires_verified_root_and_base(self):
        args = self.baseline()
        details = self.diagnostic(MIGRATIONS, "diff", 0, *args)
        self.assertEqual((details["count"], details["paths"]), (0, []))
        result = self.cli(MIGRATIONS, *args)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"0 changed", result.stderr)
        self.diagnostic(MIGRATIONS, "diff", 1, "--base", "HEAD")
        self.diagnostic(MIGRATIONS, "diff", 1, *args, "--repo", self.root / "missing")
        (self.root / "subdir").mkdir()
        self.diagnostic(MIGRATIONS, "diff", 1, *args, "--repo", self.root / "subdir")
        self.diagnostic(MIGRATIONS, "diff", 1, *args, "--repo", self.root / ".git")

    def test_migration_nul_paths_missing_checkout_and_parent_symlink(self):
        args = self.baseline()
        name = f"{SQL}/nested/01 change.sql"
        path = self.root / name
        path.parent.mkdir(parents=True)
        path.write_text("SELECT 1;\n")
        sibling = self.root / f"{SQL}-old/other.sql"
        sibling.parent.mkdir()
        sibling.write_text("SELECT 2;\n")
        self.git("add", name, str(sibling))
        self.git("commit", "-qm", "sql")
        self.assertEqual(self.diagnostic(MIGRATIONS, "diff", 0, *args)["paths"], [name])
        self.assertEqual(self.cli(MIGRATIONS, *args).stdout, name.encode() + b"\0")
        path.parent.rename(self.root / "elsewhere")
        self.diagnostic(MIGRATIONS, "diff", 1, *args)
        path.parent.symlink_to(self.root / "elsewhere", target_is_directory=True)
        self.diagnostic(MIGRATIONS, "diff", 1, *args)
        self.assertEqual(self.cli(MIGRATIONS, *args).returncode, 1)

    def test_board_preserves_status_and_only_reports_validated_output(self):
        policy = self.root / "scripts"
        policy.mkdir()
        runner = policy / "board-validation.sh"
        args = ("frontends", self.root, self.root, self.root, "--frontend-phase", "prepare")
        runner.write_text('echo private-input\nprintf "layout=workspace\\n" > "$8"\n')
        details = self.diagnostic(BOARD, "prepare", 0, *args)
        self.assertEqual(details["output"], "layout=workspace")
        self.assertEqual((self.root / "output").read_text(), "layout=workspace\n")
        for body, status in (("", 2), ("exit 17", 17), ('echo private-input > "$8"', 2),
                             ('echo private-input > "$8"\nexit 19', 19)):
            with self.subTest(body=body):
                runner.write_text(body)
                self.diagnostic(BOARD, "prepare", status, *args)
        runner.write_text("")
        self.diagnostic(BOARD, "lint", 0, *args[:-1], "lint")
        self.assertEqual((self.root / "output").read_text(), "layout=workspace\n")


if __name__ == "__main__":
    unittest.main()
