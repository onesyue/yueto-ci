"""Real Git histories exercise the same selector used by public validation."""
import json
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def select(self, base=None, *args):
        return subprocess.run([sys.executable, str(SELECTOR), "--repo", str(self.repo),
                               "--base", self.base if base is None else base, *args],
                              capture_output=True, timeout=10, check=False)

    def test_json_sorted_verified_changes_and_empty_range(self):
        self.write(SQL, "SELECT 1;")
        base = self.commit()
        empty = self.select(base, "--json")
        self.assertEqual((empty.returncode, empty.stderr), (0, b""))
        self.assertEqual(json.loads(empty.stdout), {
            "ok": True, "checked": 0, "errors": [], "dry_run": True,
            "base": base, "count": 0, "migrations": [], "risk": "pass", "diagnostics": [],
        })
        earlier = SQL.replace("223", "100")
        self.write(earlier, "SELECT 2;")
        self.write(SQL, "SELECT 3;")
        self.commit()
        result = self.select(base, "--json")
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        plan = json.loads(result.stdout)
        self.assertTrue(plan["dry_run"])
        self.assertEqual((plan["ok"], plan["checked"], plan["errors"]), (True, 2, []))
        self.assertEqual((plan["base"], plan["count"]), (base, 2))
        self.assertEqual(plan["migrations"], [{"path": earlier, "reason": "added"},
                                             {"path": SQL, "reason": "modified"}])
        self.assertEqual(plan["risk"], "warn")
        self.assertEqual([(item["code"], item["path"]) for item in plan["diagnostics"]],
                         [("non_monotonic_version", earlier), ("modified_migration", SQL)])
        self.assertEqual(plan["diagnostics"][0]["base_max"], 223)
        self.assertTrue(all(item["hint"] for item in plan["diagnostics"]))
        invalid = self.select("HEAD", "--json")
        self.assertEqual((invalid.returncode, invalid.stdout), (1, b""))
        error = json.loads(invalid.stderr)
        self.assertEqual((error["ok"], error["checked"]), (False, 0))
        self.assertIn("migration_base", error["errors"][0])
        self.assertNotIn("migrations", error)

    def test_numeric_order_is_independent_of_padding_and_diff_order(self):
        self.write(SQL.replace("223", "008"), "SELECT 8;")
        base = self.commit()
        for version in ("9", "10"):
            self.write(SQL.replace("223", version), f"SELECT {version};")
        self.commit()
        plan = json.loads(self.select(base, "--json").stdout)
        self.assertEqual((plan["risk"], plan["diagnostics"], plan["count"]), ("pass", [], 2))
        # The highest version is unchanged and is not in the next diff.
        base = self.git("rev-parse", "HEAD")
        self.write(SQL.replace("223", "007"), "SELECT 7;")
        self.commit()
        result = self.select(base, "--json")
        self.assertEqual(result.returncode, 0)
        plan = json.loads(result.stdout)
        self.assertEqual(plan["risk"], "warn")
        self.assertEqual(plan["diagnostics"][0]["base_max"], 10)
        self.assertEqual(plan["diagnostics"][0]["version"], 7)

    def test_duplicate_versions_in_range_or_baseline_block_before_emitting_paths(self):
        self.write(SQL, "SELECT 1;")
        middle = self.commit()
        self.write(SQL.replace("223_fixture", "0223_other"), "SELECT 2;")
        self.commit()
        for base in (self.base, middle):
            with self.subTest(base=base):
                result = self.select(base, "--json")
                self.assertEqual((result.returncode, result.stdout), (1, b""))
                error = json.loads(result.stderr)
                self.assertEqual((error["ok"], error["risk"]), (False, "block"))
                self.assertEqual(error["diagnostics"][0]["code"], "duplicate_version")
                self.assertTrue(error["diagnostics"][0]["hint"])
                self.assertNotIn("migrations", error)
                self.assertNotIn(b"other", result.stderr)
                self.assertEqual(self.select(base).stdout, b"")

    def test_invalid_filenames_block_without_disclosing_paths(self):
        for name in ("123.sql", "123_.sql", "123wrong.sql", "abc_test.sql", "１２３_test.sql",
                     "123_bad\nname.sql", "123_new.SQL", "sub/123_test.sql"):
            with self.subTest(name=name):
                path = SQL.replace("223_fixture.sql", name)
                self.write(path, "SELECT 1;")
                self.commit()
                result = self.select(self.base, "--json")
                self.assertEqual((result.returncode, result.stdout), (1, b""))
                error = json.loads(result.stderr)
                self.assertEqual(error["diagnostics"][0]["code"], "invalid_filename")
                self.assertIn(".sql", error["diagnostics"][0]["hint"])
                self.assertNotIn(path, str(error))
                (self.repo / path).unlink()

    def test_empty_sql_diff_across_distinct_commits_is_verified(self):
        self.write("README", "documentation only")
        self.commit()
        result = self.select(self.base, "--json")
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        plan = json.loads(result.stdout)
        self.assertEqual((plan["risk"], plan["count"], plan["diagnostics"]), ("pass", 0, []))

    def test_failed_git_and_missing_arguments_never_emit_a_plan(self):
        for args, code in ((["--base", "f" * 40], 1), (["--private-fixture"], 2), (["--help"], 2)):
            with self.subTest(code=code):
                result = subprocess.run(
                    [sys.executable, str(SELECTOR), "--json", "--repo", str(self.repo), *args],
                    capture_output=True, timeout=10, check=False,
                )
                self.assertEqual((result.returncode, result.stdout), (code, b""))
                self.assertNotIn(str(self.repo).encode(), result.stderr)
                self.assertNotIn(b"private-fixture", result.stderr)
                error = json.loads(result.stderr)
                self.assertFalse(error["ok"])
                self.assertEqual(error["checked"], 0)
                self.assertTrue(error["errors"])
                self.assertEqual(error["risk"], "block")
                self.assertTrue(error["diagnostics"][0]["hint"])

    def test_truncated_or_empty_diff_fields_are_not_an_empty_range(self):
        changed = runpy.run_path(str(SELECTOR))["changed"]
        for raw in (b"\0", b"A\0", b"A\0\0", b"\0path\0", b"M\0path"):
            with self.subTest(raw=raw):
                def fake_git(repo, command, *args, raw=raw, **kwargs):
                    if command == "diff":
                        return raw
                    return b"commit" if command == "cat-file" else self.base.encode()

                with patch.dict(changed.__globals__, git=fake_git), self.assertRaisesRegex(ValueError, "diff"):
                    changed(self.repo, self.base)

    def test_unexpected_diff_paths_rejected_before_reading_files(self):
        changed = runpy.run_path(str(SELECTOR))["changed"]
        for path in ("/" + SQL, "other/" + SQL, SQL.replace("223", "../223"),
                     SQL.replace("migrations/", "migrations-other/"), SQL + ".txt"):
            with self.subTest(path=path):
                def fake_git(repo, command, *args, path=path, **kwargs):
                    if command == "diff":
                        return f"A\0{path}\0".encode()
                    return b"commit" if command == "cat-file" else self.base.encode()

                with patch.dict(changed.__globals__, git=fake_git), self.assertRaisesRegex(ValueError, "path"):
                    changed(self.repo, self.base)

    def test_whole_batch_with_final_non_sql_commit(self):
        self.write(SQL, "SELECT 1;\n")
        self.commit()
        self.write("README", "later non-SQL commit")
        self.commit()
        result = self.select()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, SQL.encode() + b"\0")
        self.assertEqual(self.select(self.git("rev-parse", "HEAD^")).stdout, b"")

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
        self.assertIn(f": D {SQL}".encode(), result.stderr)
        rejected = self.select(baseline, "--json")
        self.assertEqual((rejected.returncode, rejected.stdout), (1, b""))
        self.assertNotIn(SQL.encode(), rejected.stderr)
        self.assertIn("deletion", json.loads(rejected.stderr)["errors"][0])

    def test_zero_changes_is_only_green_with_verified_base(self):
        result = self.select()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"0 changed", result.stderr)

    def test_workflow_invokes_selector_before_reading_output(self):
        workflow = workflow_text()
        sql = workflow.split("- name: Lint changed YueOps SQL migrations", 1)[1].split("\n  build:", 1)[0]
        self.assertIn('python3 .ci-policy/scripts/changed-migrations.py --base "$MIGRATION_BASE" > "$migration_list"', sql)
        self.assertIn("mapfile -d '' -t migrations <", sql)
        self.assertNotIn("HEAD^", sql)
        self.assertNotIn("git ls-tree", sql)
        self.assertIn('MIGRATION_BASE: ${{ github.event.inputs.migration_base', sql)
