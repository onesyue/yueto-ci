"""Offline CLI checks for candidate handoffs and SQL migration coverage."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
RECEIPT = SCRIPTS / "candidate-receipt.py"
ARTIFACT = SCRIPTS / "candidate-artifact.py"
MIGRATIONS = SCRIPTS / "changed-migrations.py"


class OfflineCLI(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = dict(
            os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"
        )

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, *args],
            env=self.env,
            capture_output=True,
            check=False,
            timeout=10,
        )

    def summary(self, *args, ok=True):
        result = self.cli(*args, "--json")
        self.assertEqual(result.returncode, 0 if ok else 1, result)
        self.assertEqual(result.stderr, b"")
        report = json.loads(result.stdout)
        self.assertIs(report["ok"], ok)
        self.assertTrue(report["hint"])
        if not ok:
            self.assertTrue(report["error"])
        return report


class ReceiptTest(OfflineCLI):
    def setUp(self):
        super().setUp()
        self.path = self.root / "receipt.json"
        self.env.update(
            CANDIDATE_SERVICE="app",
            CANDIDATE_REPOSITORY="onesyue/app",
            CANDIDATE_SOURCE_SHA="a" * 40,
            GITHUB_SHA="b" * 40,
            GITHUB_RUN_ID="23",
            GITHUB_RUN_ATTEMPT="2",
            CANDIDATE_DIGEST="sha256:" + "c" * 64,
            CANDIDATE_BUILT_ATTEMPT="",
        )

    def test_write_once_and_verify_the_original_attempt_on_retry(self):
        written = self.summary(RECEIPT, "write", self.path)
        self.assertEqual(written["schema"], 1)
        original = self.path.read_bytes()
        self.summary(RECEIPT, "write", self.path, ok=False)
        self.env.update(GITHUB_RUN_ATTEMPT="4", CANDIDATE_BUILT_ATTEMPT="2")
        report = self.summary(RECEIPT, "read", self.path)
        self.assertEqual(report["run_attempt"], "2")
        self.assertTrue(report["digest_valid"])
        self.assertEqual(self.path.read_bytes(), original)
        plain = self.cli(RECEIPT, "read", self.path)
        self.assertEqual(
            plain.stdout, f"digest={self.env['CANDIDATE_DIGEST']}\n".encode()
        )
        self.env["CANDIDATE_BUILT_ATTEMPT"] = "3"
        self.summary(RECEIPT, "read", self.path, ok=False)

    def test_missing_corrupt_and_ambiguous_fields_never_release_a_digest(self):
        self.summary(RECEIPT, "read", self.path, ok=False)
        created = self.cli(RECEIPT, "write", self.path)
        self.assertEqual((created.returncode, created.stdout), (0, b""))
        valid = json.loads(self.path.read_bytes())
        self.env["CANDIDATE_BUILT_ATTEMPT"] = "2"
        cases = {
            "truncated": b"{",
            "encoding": b"\xff",
            "array": b"[]",
            "duplicate": b'{"schema": 2,' + self.path.read_bytes()[1:],
            "no service": json.dumps(
                {k: v for k, v in valid.items() if k != "service"}
            ).encode(),
            "no digest": json.dumps(
                {k: v for k, v in valid.items() if k != "digest"}
            ).encode(),
            "boolean schema": json.dumps({**valid, "schema": True}).encode(),
            "float schema": json.dumps({**valid, "schema": 1.0}).encode(),
            "numeric attempt": json.dumps({**valid, "run_attempt": 2}).encode(),
            "bad digest": json.dumps({**valid, "digest": ["bad"]}).encode(),
        }
        for label, data in cases.items():
            with self.subTest(label=label):
                self.path.write_bytes(data)
                report = self.summary(RECEIPT, "read", self.path, ok=False)
                self.assertNotIn(valid["digest"], json.dumps(report))
                plain = self.cli(RECEIPT, "read", self.path)
                self.assertEqual((plain.returncode, plain.stdout), (1, b""))
                self.assertTrue(plain.stderr.startswith(b"candidate receipt refused: "))


class ArtifactTest(OfflineCLI):
    def setUp(self):
        super().setUp()
        self.path = self.root / "artifacts.json"
        self.args = (
            ARTIFACT,
            "select",
            "--family",
            "candidate",
            "--service",
            "app",
            "--run-id",
            "23",
            "--run-attempt",
            "11",
        )
        self.selected = {"name": "candidate-23-10-app", "expired": False}

    def test_offline_selection_is_order_independent_and_keeps_plain_output(self):
        entries = [
            self.selected,
            {"name": "candidate-23-2-app", "expired": False},
            {"name": "candidate-23-11-app", "expired": True},
        ]
        self.path.write_text(json.dumps({"artifacts": entries}))
        args = (*self.args, "--artifacts", self.path)
        report = self.summary(*args)
        self.assertEqual(report["built_attempt"], "10")
        self.assertEqual(report["name"], self.selected["name"])
        self.assertEqual(report["artifact_count"], 3)
        self.path.write_text(json.dumps(entries[::-1]))
        self.assertEqual(self.summary(*args), report)
        self.assertEqual(
            self.cli(*args).stdout, b"built_attempt=10\nname=candidate-23-10-app\n"
        )

    def test_offline_mode_never_invokes_gh_and_checks_the_entire_list(self):
        gh = self.root / "gh"
        gh.write_text('#!/bin/sh\necho called > "$0.called"\n')
        gh.chmod(0o755)
        self.env["PATH"] = str(self.root)
        self.assertIn("--artifacts", self.summary(*self.args, ok=False)["error"])
        self.assertFalse((self.root / "gh.called").exists())
        for data in (
            [],
            {},
            [self.selected] * 2,
            [self.selected, {}],
            [{"name": self.selected["name"]}],
            [self.selected, {"name": "other", "expired": "false"}],
        ):
            with self.subTest(data=data):
                self.path.write_text(json.dumps(data))
                report = self.summary(*self.args, "--artifacts", self.path, ok=False)
                self.assertNotIn("name", report)
        self.path.write_text(
            '[{"name":"candidate-23-10-app","expired":true,"expired":false}]'
        )
        report = self.summary(*self.args, "--artifacts", self.path, ok=False)
        self.assertIn("duplicate", report["error"])


class MigrationTest(OfflineCLI):
    def git(self, *args):
        return subprocess.check_output(
            ["git", *args], cwd=self.root, env=self.env, text=True, timeout=10
        ).strip()

    def commit(self):
        self.git("add", "-A")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "SQL",
        )
        return self.git("rev-parse", "HEAD")

    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        self.sql = Path("telegram-bot/yue/migrations")
        (self.root / self.sql).mkdir(parents=True)
        self.old = self.sql / "z.sql"
        (self.root / self.old).write_text("SELECT 1;\n")
        self.args = (MIGRATIONS, "--repo", self.root, "--base", self.commit())

    def test_empty_diff_is_success_but_missing_history_is_not(self):
        plain = self.cli(*self.args)
        self.assertEqual((plain.returncode, plain.stdout), (0, b""))
        self.assertIn(b"0 changed file(s)", plain.stderr)
        empty = self.summary(*self.args)
        self.assertEqual((empty["count"], empty["migrations"]), (0, []))
        (self.root / "notes").write_text("No SQL changes")
        self.commit()
        self.assertEqual(self.summary(*self.args), empty)
        failure = self.summary(*self.args[:-1], "f" * 40, ok=False)
        self.assertNotIn("count", failure)

    def test_classification_is_sorted_even_with_a_custom_git_order(self):
        added = self.sql / "a file.sql"
        (self.root / added).write_text("SELECT 2;\n")
        (self.root / self.old).write_text("SELECT 3;\n")
        self.commit()
        order = self.root / "reverse"
        order.write_text(f"{self.old}\n")
        self.git("config", "diff.orderFile", str(order))
        report = self.summary(*self.args)
        self.assertEqual(
            report["migrations"],
            [
                {"path": str(added), "status": "added"},
                {"path": str(self.old), "status": "modified"},
            ],
        )
        self.assertEqual(self.cli(*self.args).stdout, f"{added}\0{self.old}\0".encode())
        (self.root / self.old).write_text("uncommitted")
        self.summary(*self.args, ok=False)
        self.assertEqual(self.cli(*self.args).stdout, b"")

    def test_deletion_is_classified_and_refused(self):
        (self.root / self.old).unlink()
        self.commit()
        report = self.summary(*self.args, ok=False)
        self.assertEqual(
            report["migrations"], [{"path": str(self.old), "status": "deleted"}]
        )
