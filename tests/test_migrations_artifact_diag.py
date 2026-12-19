"""Exercise offline diagnostics and the workflow CLI contracts without credentials."""

import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SQL = Path("telegram-bot/yue/migrations")


class OfflineDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "workflow-output"
        self.env = dict(
            os.environ, GITHUB_OUTPUT=str(self.output), GIT_CONFIG_GLOBAL=os.devnull
        )

    def cli(self, check, *args, code=0):
        proc = subprocess.run(
            [sys.executable, SCRIPTS / f"{check}.py", *args],
            cwd=self.root,
            capture_output=True,
            check=False,
            timeout=10,
            env=self.env,
        )
        self.assertEqual(proc.returncode, code, proc.stderr)
        self.assertNotIn(b"Traceback", proc.stderr)
        return proc

    def summary(self, check, *args, code=0):
        proc = self.cli(check, *args, "--json", code=code)
        self.assertEqual(proc.stderr, b"")
        self.assertFalse(self.output.exists())
        data = json.loads(proc.stdout)
        self.assertEqual(set(data), {"check", "ok", "counts", "items"})
        self.assertEqual(data["check"], check)
        self.assertIs(data["ok"], code == 0)
        self.assertIsInstance(data["counts"], dict)
        self.assertIsInstance(data["items"], list)
        if code:
            self.assertTrue(any(item.get("error") for item in data["items"]))
        return data

    def git(self, *args):
        return (
            subprocess.check_output(
                [
                    "git",
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=ci@example.org",
                    *args,
                ],
                cwd=self.root,
                env=self.env,
            )
            .decode()
            .strip()
        )

    def migrations(self):
        self.git("init", "-q")
        (self.root / SQL).mkdir(parents=True)
        (self.root / SQL / "z.sql").write_text("SELECT 1;")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        base = self.git("rev-parse", "HEAD")
        for name in ("z.sql", "a file.sql"):
            (self.root / SQL / name).write_text("SELECT 2;")
        self.git("add", ".")
        self.git("commit", "-qm", "change")
        return ["changed-migrations", "--base", base]

    def test_sorted_migrations_and_empty_range(self):
        args = self.migrations()
        order = self.root / "order"
        order.write_text("*z.sql\n")
        self.git("config", "diff.orderFile", str(order))
        data = self.summary(*args)
        self.assertEqual(data["counts"]["changed"], 2)
        self.assertEqual(
            data["items"],
            [
                {"path": f"{SQL}/a file.sql", "status": "A"},
                {"path": f"{SQL}/z.sql", "status": "M"},
            ],
        )
        args[-1] = self.git("rev-parse", "HEAD")
        empty = self.summary(*args)
        self.assertEqual(empty["counts"]["changed"], 0)
        self.assertEqual(empty["items"], [])
        self.assertEqual(self.cli(*args).stdout, b"")

    def test_invalid_migration_coverage_never_emits_paths(self):
        args = self.migrations()
        self.summary(*args[:-1], "HEAD", code=1)
        self.summary(*args, "--repo", SQL, code=1)
        self.assertEqual(self.cli(*args, "--repo", SQL, code=1).stdout, b"")
        (self.root / SQL / "z.sql").write_text("dirty")
        self.summary(*args, code=1)
        self.assertEqual(self.cli(*args, code=1).stdout, b"")

    def test_malformed_migration_diff_is_not_an_empty_range(self):
        parse = runpy.run_path(str(SCRIPTS / "changed-migrations.py"))["parse_diff"]
        entry = f"A\0{SQL}/x.sql\0".encode()
        for raw in (
            b"A\0",
            b"A\0\0",
            b"M\0\xff\0",
            entry[:-1],
            entry * 2,
            b"A\0outside.sql\0",
            f"M\0{SQL}/../escape.sql\0".encode(),
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse(raw)

    def test_artifact_selection_is_independent_of_list_order(self):
        args = [
            "candidate-artifact",
            "select",
            "--family",
            "candidate",
            "--run-id",
            "7",
            "--run-attempt",
            "3",
            "--service",
            "web",
        ]
        path = self.root / "list"
        entries = [
            {"name": f"candidate-7-{n}-web", "expired": n == 3} for n in (4, 2, 3, 1)
        ]
        path.write_text(json.dumps({"artifacts": entries}))
        first = self.summary(*args, "--artifacts", path)
        self.assertEqual(first["counts"], {"artifacts": 4, "selected": 1})
        self.assertEqual(
            first["items"], [{"built_attempt": "2", "name": "candidate-7-2-web"}]
        )
        path.write_text(json.dumps(entries[::-1]))
        self.assertEqual(self.summary(*args, "--artifacts", path), first)
        path.write_text(
            json.dumps([*entries, {"name": "notes-👩‍💻", "expired": False}])
        )
        self.assertEqual(
            self.cli(*args, "--artifacts", path).stdout,
            b"built_attempt=2\nname=candidate-7-2-web\n",
        )
        self.env["PATH"] = ""
        missing = self.summary(*args, code=1)
        self.assertIn("--artifacts", missing["items"][0]["error"])

    def test_malformed_artifacts_do_not_select_a_handoff(self):
        path = self.root / "list"
        args = [
            "candidate-artifact",
            "select",
            "--family",
            "admission",
            "--run-id",
            "7",
            "--run-attempt",
            "1",
            "--artifacts",
            path,
        ]
        good = b'{"name":"ops-admission-7-1","expired":false}'
        for payload in (
            b"",
            b" \n",
            b"\xff",
            b"{}",
            b"[]",
            b'{"artifacts":null}',
            b"[null]",
            b'[{"name":"ops-admission-7-1","expired":"false"}]',
            b'[{"name":"other","name":"ops-admission-7-1"}]',
            b"[" + good + b"," + good + b"]",
            b"[" + good + b',{"name":"\\n"}]',
        ):
            with self.subTest(payload=payload):
                path.write_bytes(payload)
                data = self.summary(*args, code=1)
                self.assertEqual(data["counts"]["selected"], 0)
                self.assertEqual(self.cli(*args, code=1).stdout, b"")

    def test_board_markers_are_read_only_and_preserve_phase_failure(self):
        result = self.root / "result"
        args = [
            "board-validation-output",
            "frontends",
            "--frontend-phase",
            "prepare",
            "--result",
            result,
        ]
        result.write_bytes(b"layout=workspace\n")
        data = self.summary(*args)
        self.assertEqual(data["items"], [{"key": "layout", "value": "workspace"}])
        self.assertEqual(data["counts"]["outputs"], 1)
        for invalid in ("", "0_0", "-1", "256"):
            with self.subTest(invalid=invalid):
                self.summary(*args, "--exit-code", invalid, code=2)
        result.write_bytes(b"visual=compared\n")
        failed = self.summary(
            "board-validation-output",
            "e2e",
            "--frontend-phase",
            "test",
            "--result",
            result,
            "--exit-code",
            "19",
            code=19,
        )
        self.assertIn({"key": "visual", "value": "compared"}, failed["items"])

    def test_board_missing_empty_invalid_and_unsafe_results(self):
        result = self.root / "result"
        args = [
            "board-validation-output",
            "frontends",
            "--frontend-phase",
            "prepare",
            "--result",
            result,
        ]
        self.summary(*args, code=2)
        self.summary(*args, "--exit-code", "7", code=7)
        optional = self.summary(
            "board-validation-output",
            "components",
            "--frontend-phase",
            "test",
            "--result",
            result,
        )
        self.assertEqual(optional["items"], [])
        for payload in (b"", b"layout=workspace\nbad=x\n", b"\xff", b"x" * 257):
            with self.subTest(payload=payload):
                result.write_bytes(payload)
                self.summary(*args, code=2)
        result.unlink()
        result.symlink_to("missing")
        self.summary(*args, code=2)
