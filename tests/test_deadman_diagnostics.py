"""Offline diagnostics must never echo receipt contents or transport errors."""

from __future__ import annotations

import errno
import io
import json
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT), *sys.path]):
    from deadman.canonical.scripts import deadman_producer as producer
    from deadman.canonical.scripts import ops_host_public as hosts

SCRIPT = Path(producer.__file__)
CANONICAL = SCRIPT.parents[1]
PRIVATE = "https://user:password@example.invalid/webhook/secret?token=private"
AUTH = "Authorization: Bearer do-not-log"
NOW = 1_000_000


class DiagnosticTests(unittest.TestCase):
    def diagnose(self, *args: str, stdin: str = "", code: int = 1) -> dict:
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, "stdin", io.StringIO(stdin)),
            patch.object(producer.time, "time", return_value=NOW),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            try:
                result = producer.main([*args, "--json"])
            except SystemExit as exc:
                result = exc.code
        self.assertEqual(result, code)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        for secret in ("password", "webhook", "private", "Bearer", "do-not-log"):
            self.assertNotIn(secret, out.getvalue())
        summary = json.loads(out.getvalue())
        self.assertEqual(summary["exit_code"], code)
        return summary

    def test_receipt_boundaries_and_redaction(self):
        for age, state, reason in [
            (2700, "ok", "ok"),
            (2700.25, "stale", "stale"),
            (-2700, "ok", "ok"),
            (-2700.25, "corrupt", "clock_skew"),
        ]:
            with self.subTest(age=age):
                raw = json.dumps(
                    {"epoch": NOW - age, "status": "ok", "seq": PRIVATE, "ts": AUTH}
                )
                result = self.diagnose(
                    "--receipt", "-", stdin=raw, code=int(state != "ok")
                )
                self.assertEqual(result["operation"], "receipt")
                self.assertEqual(result["state"], state)
                self.assertEqual(result["reason"], reason)
                self.assertEqual(result["age_seconds"], age)
                self.assertEqual(result["max_age_seconds"], 2700)

    def test_file_limit_and_degraded_details(self):
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "private"
            args = ("--receipt", str(receipt), "--max-age-seconds", "5")
            self.assertEqual(self.diagnose(*args)["state"], "missing")
            receipt.write_bytes(b"\xff")
            self.assertEqual(self.diagnose(*args)["state"], "corrupt")
            for age, state in [(5, "degraded"), (6, "stale")]:
                receipt.write_text(
                    json.dumps(
                        {
                            "epoch": NOW - age,
                            "status": "degraded",
                            "problems": [AUTH, PRIVATE],
                        }
                    )
                )
                self.assertEqual(self.diagnose(*args)["state"], state)

    def test_bad_receipts_fail_closed(self):
        self.assertEqual(self.diagnose("--receipt", "-", stdin=" ")["state"], "missing")
        malformed = [
            "{",
            "[]",
            "null",
            "{}",
            "[" * 1200 + "]" * 1200,
            '{"epoch":1000000,"status":"ok","problems":[{}]}',
            '{"epoch":1000000,"status":[]}',
            '{"epoch":1000000,"status":"degraded","status":"ok"}',
            '{"epoch":1000000,"status":"ok","data":{"k":0,"k":1}}',
            '{"epoch":1000000,"status":"ok","data":NaN}',
        ]
        for epoch in [
            "true",
            "null",
            '"123"',
            "NaN",
            "Infinity",
            "-Infinity",
            "1e999",
            "9" * 400,
        ]:
            malformed.append('{"status":"ok","epoch":' + epoch + "}")
        for index, raw in enumerate(malformed):
            with self.subTest(index=index):
                self.assertEqual(
                    self.diagnose("--receipt", "-", stdin=raw)["state"], "corrupt"
                )

    def test_age_is_measured_after_reading(self):
        with patch.object(producer.time, "time", return_value=NOW) as clock:

            def delayed_read():
                clock.return_value += 1
                return json.dumps({"epoch": NOW - 2700, "status": "ok"})

            with (
                patch.object(sys, "stdin", io.StringIO()) as stream,
                patch.object(stream, "read", side_effect=delayed_read),
                redirect_stdout(io.StringIO()) as output,
            ):
                self.assertEqual(producer.main(["--receipt", "-", "--json"]), 1)
        self.assertEqual(json.loads(output.getvalue())["state"], "stale")

    def test_damaged_mirror_is_not_executed(self):
        error = producer.ProducerError("digest_mismatch", PRIVATE)
        with (
            patch.object(producer, "check", side_effect=error),
            patch.object(producer.runpy, "run_path") as execute,
        ):
            result = self.diagnose("--receipt", "-")
        self.assertEqual(
            (result["operation"], result["reason"]), ("receipt", "digest_mismatch")
        )
        execute.assert_not_called()

    def test_json_usage_errors_do_not_echo_argv(self):
        for args in [
            ("--receipt", "-", "--max-age-seconds", "0"),
            ("--receipt", "-", "--max-age-seconds", PRIVATE),
            ("--check", "--invalid=" + AUTH),
            ("--check", "--receipt", "-"),
            ("--receipt", "-", "--root", PRIVATE),
        ]:
            with self.subTest(args=args):
                self.assertEqual(
                    self.diagnose(*args, code=2)["reason"], "invalid_arguments"
                )
        self.assertEqual(self.diagnose("--apply")["reason"], "missing_repo")
        self.assertEqual(
            self.diagnose("--check", "--sha", PRIVATE)["reason"], "unexpected_sha"
        )

    def test_standalone_producer_default_and_json(self):
        pin = json.loads((CANONICAL / producer.PIN_NAME).read_bytes())
        for flags in ([], ["--json"]):
            run = subprocess.run(
                [sys.executable, str(SCRIPT), "--check", *flags],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            )
            self.assertEqual(run.stderr, "")
            if flags:
                self.assertEqual(
                    json.loads(run.stdout),
                    {
                        "operation": "check",
                        "state": "ok",
                        "exit_code": 0,
                        "copies": 2,
                        "repo_checked": False,
                    },
                )
            else:
                self.assertEqual(run.stdout, f"deadman producer: ok ({pin['sha']})\n")

    def test_malformed_pins_including_nested_duplicates(self):
        pin = (CANONICAL / producer.PIN_NAME).read_bytes()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / producer.PIN_NAME
            for raw in (
                b"\xff",
                b"[]",
                b'{"sha":',
                b"[" * 1500 + b"]" * 1500,
                pin.replace(b'"source":', b'"source":"private","source":', 1),
                pin.replace(b'"sha":', b'"sha":NaN,"sha":', 1),
            ):
                path.write_bytes(raw)
                self.assertEqual(
                    self.diagnose("--check", "--root", directory)["reason"],
                    "invalid_pin",
                )

    def test_apply_checks_all_inputs_before_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            args = (
                "--apply",
                "--root",
                directory,
                "--repo",
                directory,
                "--sha",
                "a" * 40,
            )
            for bad in [
                b"null",
                b"\xff",
                b'{"schema_version":true}',
                b'{"schema_version":0,"schema_version":1}',
            ]:
                with patch.object(producer, "blob_at", side_effect=[b"checker", bad]):
                    self.assertEqual(self.diagnose(*args)["reason"], "invalid_contract")
                self.assertEqual(list(Path(directory).iterdir()), [])
            with patch.object(
                producer, "blob_at", side_effect=[b"checker", TimeoutError(AUTH)]
            ):
                self.assertEqual(self.diagnose(*args)["reason"], "timeout")
            self.assertEqual(list(Path(directory).iterdir()), [])
            with patch.object(
                producer, "blob_at", side_effect=[b"checker", b'{"schema_version":1}']
            ):
                self.assertEqual(self.diagnose(*args, code=0)["operation"], "apply")
            self.assertEqual(
                self.diagnose("--check", "--root", directory, code=0)["state"], "ok"
            )
            (Path(directory) / producer.COPIES[0][1]).write_bytes(AUTH.encode())
            self.assertEqual(
                self.diagnose("--check", "--root", directory)["reason"],
                "digest_mismatch",
            )

    def test_git_timeout_network_and_local_errors(self):
        args = ("--check", "--repo", PRIVATE)
        for error, reason in [
            (subprocess.TimeoutExpired(PRIVATE, 30, stderr=AUTH.encode()), "timeout"),
            (ConnectionRefusedError(AUTH), "network"),
            (socket.gaierror(AUTH), "network"),
            (OSError(errno.ENETUNREACH, PRIVATE), "network"),
            (PermissionError(AUTH), "io"),
        ]:
            with (
                self.subTest(reason=reason),
                patch.object(subprocess, "run", side_effect=error) as run,
            ):
                self.assertEqual(self.diagnose(*args)["reason"], reason)
                self.assertEqual(run.call_args.kwargs["timeout"], 30)
        for message, reason in [
            ("Connection timed out", "timeout"),
            ("Could not resolve host", "network"),
            ("bad object in /tmp/timeouts", "missing_commit"),
        ]:
            failure = subprocess.CompletedProcess(
                [], 128, b"", f"{message}: {PRIVATE} {AUTH}".encode()
            )
            with patch.object(subprocess, "run", return_value=failure):
                self.assertEqual(self.diagnose(*args)["reason"], reason)

    def test_receipt_transport_failures(self):
        for exc, reason in [
            (TimeoutError(PRIVATE), "timeout"),
            (ConnectionResetError(AUTH), "network"),
        ]:
            with patch.object(
                Path,
                "read_text",
                side_effect=[
                    (CANONICAL / producer.PIN_NAME).read_text(),
                    exc,
                ],
            ):
                result = self.diagnose("--receipt", "private")
            self.assertEqual((result["state"], result["reason"]), ("missing", reason))


class ConfigTests(unittest.TestCase):
    def test_malformed_config_does_not_trace_or_echo_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private"
            for raw in (
                b"\xff",
                b"null",
                b"[]",
                b"[" * 1200 + b"]" * 1200,
                PRIVATE.encode(),
                b'{"transport":{"host_role":"wrong","host_role":"panel_host_public"}}',
                b'{"transport":{"host_role":"panel_host_public","host":null}}',
                b'{"transport":{"host_role":"panel_host_public"},"other":1e999}',
            ):
                path.write_bytes(raw)
                with self.assertRaises(SystemExit) as error:
                    hosts.resolve_ops_host_public(
                        contract=path, env={hosts.ENV_NAME: "203.0.113.1"}
                    )
                self.assertNotIn("private", str(error.exception))
            role = {"name": hosts.ROLE, "kind": "ipv4", "current": "203.0.113.1"}
            for version, roles in [(True, [role]), (1, [role, {**role, "name": []}])]:
                path.write_text(json.dumps({"schema_version": version, "roles": roles}))
                with self.assertRaises(SystemExit):
                    hosts.project_ops_host_public(path)
