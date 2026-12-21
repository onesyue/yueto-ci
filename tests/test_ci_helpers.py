"""Offline checks for CI command and JSON diagnostics."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT), *sys.path]):
    from scripts.lib import ci_helpers as ci


class CommandTests(unittest.TestCase):
    def test_text_output_literal_argument_and_no_stdin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "input").write_bytes('{"name":"测试"}'.encode())
            script = (
                "import sys; assert sys.stdin.read() == ''; "
                "assert sys.argv[1] == '$HOME *'; "
                "sys.stderr.buffer.write(b'warning\\xff'); "
                "sys.stdout.buffer.write(open('input', 'rb').read())"
            )
            result = ci.run_checked(
                [sys.executable, "-c", script, "$HOME *"], timeout=10, cwd=root
            )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "warning\ufffd")
        self.assertEqual(ci.parse_json_object(result.stdout), {"name": "测试"})

    def test_invalid_input_never_starts_a_process(self):
        with patch.object(subprocess, "run") as run:
            for argv in ([], [""], "echo unsafe", ["echo", "bad\0arg"]):
                with self.subTest(argv=argv):
                    with self.assertRaises(ci.CIError) as error:
                        ci.run_checked(argv, timeout=10)
                    self.assertEqual(error.exception.code, "invalid_command")
            for value in (True, 0, -1, float("nan"), float("inf")):
                with self.subTest(value=value):
                    with self.assertRaises(ci.CIError) as error:
                        ci.run_checked(["echo"], timeout=value)
                    self.assertEqual(error.exception.code, "invalid_timeout")
            run.assert_not_called()

    def test_timeout_with_partial_binary_output(self):
        with self.assertRaises(ci.CIError) as error:
            ci.run_checked(
                [
                    sys.executable,
                    "-c",
                    "import os,time; os.write(1,b'secret\\xff'); time.sleep(10)",
                ],
                timeout=0.2,
            )
        diagnostic = error.exception.diagnostic()
        self.assertEqual(diagnostic["code"], "timeout")
        self.assertEqual(diagnostic["seconds"], 0.2)
        self.assertNotIn("secret", json.dumps(diagnostic))

    def test_unsupported_platform_timeout(self):
        with (
            patch.object(subprocess, "run", side_effect=OverflowError),
            self.assertRaises(ci.CIError) as error,
        ):
            ci.run_checked(["echo"], timeout=1e100)
        self.assertEqual(error.exception.code, "invalid_timeout")

    def test_start_error_hides_arguments(self):
        with (
            patch.object(subprocess, "run", side_effect=FileNotFoundError("secret")),
            self.assertRaises(ci.CIError) as error,
        ):
            ci.run_checked(["/missing/secret", "secret"], timeout=10)
        self.assertEqual(error.exception.code, "start_failed")
        self.assertNotIn("secret", str(error.exception))

    def test_missing_executable_under_native_or_emulated_spawn(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = str(Path(directory) / "secret")
            with self.assertRaises(ci.CIError) as error:
                ci.run_checked([missing], timeout=10)
        diagnostic = error.exception.diagnostic()
        # Emulated posix_spawn can return the child's status instead of raising.
        if diagnostic["code"] == "command_failed":
            self.assertEqual(diagnostic["returncode"], 127)
        else:
            self.assertEqual(diagnostic["code"], "start_failed")
        self.assertNotIn("secret", json.dumps(diagnostic))

    def test_exit_status_takes_precedence_over_invalid_output(self):
        script = "import os; os.write(1,b'\\xff'); os.write(2,b'secret\\xfe'); raise SystemExit(17)"
        with self.assertRaises(ci.CIError) as error:
            ci.run_checked([sys.executable, "-c", script], timeout=10)
        diagnostic = error.exception.diagnostic()
        self.assertEqual(diagnostic["code"], "command_failed")
        self.assertEqual(diagnostic["returncode"], 17)
        self.assertNotIn("secret", json.dumps(diagnostic))

    def test_invalid_stdout_is_not_silently_replaced(self):
        with self.assertRaises(ci.CIError) as error:
            ci.run_checked(
                [sys.executable, "-c", "import os; os.write(1,b'a\\xff')"], timeout=10
            )
        self.assertEqual(error.exception.code, "invalid_utf8")
        self.assertEqual(error.exception.diagnostic()["offset"], 1)


class JsonTests(unittest.TestCase):
    def test_malformed_json_reports_position_without_content(self):
        with self.assertRaises(ci.CIError) as error:
            ci.parse_json_object('{"secret":\n }')
        diagnostic = error.exception.diagnostic()
        self.assertEqual(diagnostic["code"], "invalid_json")
        self.assertEqual((diagnostic["line"], diagnostic["column"]), (2, 2))
        self.assertNotIn("secret", json.dumps(diagnostic))
        self.assertEqual(str(error.exception), diagnostic["message"])

    def test_decoder_limit_has_a_stable_diagnostic(self):
        # The nesting depth accepted by the C decoder varies with the platform.
        with (
            patch.object(json, "loads", side_effect=RecursionError),
            self.assertRaises(ci.CIError) as error,
        ):
            ci.parse_json_object("{}")
        self.assertEqual(error.exception.code, "invalid_json")

    def test_rejects_invalid_or_ambiguous_json(self):
        cases = (
            ("", "invalid_json"),
            ("{} {}", "invalid_json"),
            ("[]", "expected_object"),
            ("null", "expected_object"),
            ('{"a":{"x":1,"x":2}}', "duplicate_key"),
            ('{"n":NaN}', "invalid_number"),
            ('{"n":Infinity}', "invalid_number"),
            ('{"n":-Infinity}', "invalid_number"),
            ('{"n":1e999}', "invalid_number"),
            (b'{"x":"\xff"}', "invalid_utf8"),
        )
        for data, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(ci.CIError) as error:
                    ci.parse_json_object(data)
                self.assertEqual(error.exception.code, code)


class JsonFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "workspace"
        self.root.mkdir()

    def test_nested_regular_file_and_size_boundary(self):
        nested = self.root / "有 空格"
        nested.mkdir()
        path = nested / "result.json"
        data = b'{"items":[1.5,true,null]}'.ljust(ci.MAX_JSON_BYTES)
        path.write_bytes(data)
        relative = path.relative_to(self.root)
        self.assertEqual(
            ci.read_json_object(self.root, relative), {"items": [1.5, True, None]}
        )
        path.write_bytes(data + b" ")
        with self.assertRaises(ci.CIError) as error:
            ci.read_json_object(self.root, relative)
        self.assertEqual(error.exception.code, "file_too_large")
        self.assertEqual(error.exception.diagnostic()["limit"], ci.MAX_JSON_BYTES)

    def test_missing_files_and_read_failure(self):
        for name in ("missing", "missing/child"):
            with self.assertRaises(ci.CIError) as error:
                ci.read_json_object(self.root, name)
            self.assertEqual(error.exception.code, "missing_file")
        with (
            patch.object(os, "open", side_effect=PermissionError),
            self.assertRaises(ci.CIError) as error,
        ):
            ci.read_json_object(self.root, "input")
        self.assertEqual(error.exception.code, "read_failed")

    def test_rejects_traversal_links_and_non_regular_files(self):
        outside = self.root.parent / "outside"
        outside.write_text("{}")
        (self.root / "file-link").symlink_to(outside)
        (self.root / "dir-link").symlink_to(outside.parent)
        (self.root / "dir").mkdir()
        os.mkfifo(self.root / "pipe")
        for name in (
            "",
            ".",
            "bad\0file",
            "bad\ud800file",
            outside,
            "../outside",
            "dir/../../outside",
            "file-link",
            "dir-link/outside",
            "dir",
            "pipe",
        ):
            with self.subTest(name=name):
                with self.assertRaises(ci.CIError) as error:
                    ci.read_json_object(self.root, name)
                self.assertEqual(error.exception.code, "unsafe_path")
