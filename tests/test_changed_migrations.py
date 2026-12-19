"""Real Git histories exercise the same selector used by public validation."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from workflow_source import workflow_text

ROOT = Path(__file__).resolve().parents[1]
SELECTOR = ROOT / "scripts/changed-migrations.py"
SQL = "telegram-bot/yue/migrations/223_fixture.sql"


class ChangedMigrationsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.write("README", "baseline")
        self.base = self.commit()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def write(self, path, body):
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(body)

    def commit(self):
        self.git("add", "--all")  # Disposable fixture repository only.
        self.git("commit", "-qm", "fixture", "--no-verify")
        return self.git("rev-parse", "HEAD")

    def select(self, base=None, *, repo=None, as_json=False):
        args = [sys.executable, str(SELECTOR), "--repo", str(repo or self.repo),
                "--base", self.base if base is None else base]
        if as_json:
            args.append("--json")
        return subprocess.run(args, cwd=self.repo, check=False, capture_output=True, timeout=10)

    def test_whole_batch_with_final_non_sql_commit(self):
        self.write(SQL, "SELECT 1;\n")
        self.commit()
        self.write("README", "later non-SQL commit")
        self.commit()
        result = self.select()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, SQL.encode() + b"\0")
        empty = self.select(self.git("rev-parse", "HEAD^"))
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertEqual(empty.stdout, b"")

    def test_relative_root_selects_sql_and_subdirectory_cannot_hide_it(self):
        self.write(SQL, "SELECT 1;\n")
        self.commit()
        result = self.select(repo=".", as_json=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"base": self.base, "count": 1, "paths": [SQL]})
        below_root = self.select(repo="telegram-bot", as_json=True)
        self.assertEqual(below_root.returncode, 1)
        self.assertEqual(below_root.stdout, b"")

    def test_symlinked_migration_directory_cannot_substitute_identical_bytes(self):
        self.write(SQL, "SELECT 1;\n")
        self.commit()
        migrations = (self.repo / SQL).parent
        moved = migrations.rename(self.repo / "moved")
        migrations.symlink_to(moved, target_is_directory=True)
        result = self.select()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"regular file", result.stderr)

    def test_invalid_missing_or_non_ancestor_base_fails_without_paths(self):
        self.git("checkout", "-qb", "side")
        self.write("side", "side")
        side = self.commit()
        self.git("checkout", "-q", "--detach", self.base)
        self.write("main", "main")
        self.commit()
        for base in ("", "HEAD^", self.base[:12], "f" * 40, side):
            with self.subTest(base=base):
                result = self.select(base)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")

    def test_deleted_renamed_and_missing_checkout_sql_are_not_green(self):
        self.write(SQL, "SELECT 1;\n")
        baseline = self.commit()
        (self.repo / SQL).unlink()
        result = self.select()
        self.assertNotEqual(result.returncode, 0)  # missing checkout file
        self.write(SQL + ".renamed.sql", "SELECT 1;\n")
        self.commit()
        result = self.select(baseline)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"deletion", result.stderr)

    def test_zero_changes_is_only_green_with_verified_base(self):
        result = self.select()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"0 changed", result.stderr)
        summary = self.select(as_json=True)
        self.assertEqual(summary.returncode, 0, summary.stderr)
        self.assertEqual(json.loads(summary.stdout), {"base": self.base, "count": 0, "paths": []})

    def test_workflow_invokes_selector_before_reading_output(self):
        workflow = workflow_text()
        sql = workflow.split("- name: Lint changed YueOps SQL migrations", 1)[1].split("\n  build:", 1)[0]
        self.assertIn('python3 .ci-policy/scripts/changed-migrations.py --base "$MIGRATION_BASE" > "$migration_list"', sql)
        self.assertIn("mapfile -d '' -t migrations <", sql)
        self.assertNotIn("HEAD^", sql)
        self.assertNotIn("git ls-tree", sql)
        self.assertIn('MIGRATION_BASE: ${{ github.event.inputs.migration_base', sql)
