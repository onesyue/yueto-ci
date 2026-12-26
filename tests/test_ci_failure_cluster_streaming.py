"""Offline regression cases for pytest failure clustering."""

import importlib.util
import io
import itertools
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "clusters", Path(__file__).resolve().parents[1] / "scripts/ci-failure-clusters.py"
)
assert SPEC and SPEC.loader
clusters = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(clusters)

NODE = "tests/sample.py::test_one"


class ClusterStreamingTests(unittest.TestCase):
    def test_empty_and_control_only_logs(self):
        for log in ("", "\n \r", "\x1b[?25l\x1b[0m\x1b[2K" * 500, iter(())):
            with self.subTest(log_type=type(log)):
                self.assertEqual(clusters.parse_log(log), ({}, {"unparsed"}))

    def test_colors_hyperlinks_and_timestamp_leave_stable_identity(self):
        controls = "\x1b[?25l\x1b[38:2:1:2:3m\x1b[2K" * 200
        link = "\x1b]8;;" + "https:" + "//example.invalid" + "\x1b\\"
        log = (
            f"{controls}job\tstep\t2026-11-01T01:02:03Z FA\x1b[0mILED "
            f"{link}{NODE}\x1b]8;;\x07 - Time\x1b[1AoutError\r\n"
            "\x1b[?25h##[error]ADMISSION_REJECTED: skip baseline rejects test\n"
            "FAILED tests/broken.py::test_x\x1b[31"
        )
        self.assertEqual(
            clusters.parse_log(log),
            ({NODE: "TimeoutError"}, {"timeout", "skip_baseline"}),
        )

    def test_one_pass_generator_keeps_redaction_and_all_causes(self):
        lines = iter(
            [
                f"ERROR {NODE} - to\x1b[?25hken=private-value\n",
                "ADMISSION_ERROR: private-value\n",
                f"FAILED {NODE} - AssertionError\n",
            ]
        )
        self.assertEqual(
            clusters.parse_log(lines),
            ({NODE: "AssertionError"}, {"other", "input", "assertion"}),
        )

    def test_shard_and_frequency_ties_are_independent_of_order(self):
        other = "tests/sample.py::test_two"
        records = [
            {"run_id": run, "nodeids": [other, NODE], "reasons": {NODE: reason}}
            for run, reason in ((9, "Z"), (2, "Z"), (2, "A"), (2, ""))
        ]
        for order in itertools.permutations(records):
            rows = clusters.cluster(list(order))
            self.assertEqual([row["id"] for row in rows], [NODE, other])
            self.assertEqual(rows[0]["runs"], [2, 9])
            self.assertEqual(rows[0]["reason"], "A")

    def test_limit_excludes_crlf_on_all_inputs(self):
        log = f"FAILED {NODE}".ljust(clusters._MAX_LINE) + "\r\n"
        for source in (log, io.StringIO(log), iter([log])):
            self.assertEqual(clusters.parse_log(source), ({NODE: ""}, {"other"}))

    def test_oversized_line_never_becomes_two_records(self):
        class BoundedInput(io.StringIO):
            def readline(self, size=-1):
                if not 0 < size <= 1024 * 1024:
                    raise AssertionError("unbounded read")
                return super().readline(size)

            def read(self, *args):
                raise AssertionError("read the whole log")

            def __iter__(self):
                raise AssertionError("unbounded lines")

        log = "FAILED tests/huge.py - " + "x" * (2 * 1024 * 1024)
        log += f"ERROR tests/partial.py\nERROR {NODE} - ImportError"
        for source in (log, BoundedInput(log)):
            self.assertEqual(
                clusters.parse_log(source), ({NODE: "ImportError"}, {"import"})
            )

    def test_failed_stream_retries_without_counting_partial_output(self):
        attempts = iter(
            [
                (
                    "import sys; print('ERROR tests/stale.py'); "
                    "print('stream reset', file=sys.stderr); sys.exit(1)"
                ),
                f"print('FAILED {NODE} - NameError')",
            ]
        )
        popen = subprocess.Popen

        def fake_gh(args, **kwargs):
            if "--log-failed" in args:
                code = next(attempts)
            else:
                step = {"name": clusters.PYTEST_STEPS[0], "conclusion": "failure"}
                jobs = [{"id": 12, "conclusion": "failure", "steps": [step]}]
                payload = jobs if args[1] == "api" else [{"databaseId": 7}]
                code = f"print({json.dumps(payload)!r})"
            process = popen([sys.executable, "-c", code], **kwargs)
            if "--log-failed" in args:
                assert process.stdout is not None
                process.stdout.read = self.fail
            return process

        with (
            patch.object(subprocess, "Popen", side_effect=fake_gh),
            patch.object(clusters.time, "sleep"),
        ):
            records, stats = clusters.collect(clusters.gh_exec, "test", "build", 1)
        self.assertEqual(stats["log_errors"], 0)
        self.assertEqual(records[0]["reasons"], {NODE: "NameError"})


if __name__ == "__main__":
    unittest.main()
