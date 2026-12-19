"""Cluster failing pytest ids from fixture logs without calling gh."""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "ci_failure_clusters", ROOT / "scripts/ci-failure-clusters.py")
assert SPEC is not None and SPEC.loader is not None
CLUSTERS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CLUSTERS)

LOG = """
validate	step	2026-11-26T00:00:00.0000000Z FAILED tests/test_one.py::test_alpha - AssertionError: assert 1 == 0
validate	step	2026-11-26T00:00:00.0000001Z FAILED tests/test_one.py::test_beta - NameError: name 'MISSING' is not defined
validate	step	2026-11-26T00:00:00.0000002Z PASSED tests/test_one.py::test_ok
"""


class FailureClusterTest(unittest.TestCase):
    def offline(self, *args, data=b"", code=0):
        # Even when gh is installed on the host, this command must work without it.
        result = subprocess.run([sys.executable, str(ROOT / "scripts/ci-failure-clusters.py"), *args],
                                env={**os.environ, "PATH": ""}, input=data, capture_output=True,
                                timeout=10, check=False)
        self.assertEqual((result.returncode, result.stderr), (code, b""))
        return result.stdout.decode()

    def test_offline_counts_one_hit_per_log_and_does_not_publish_reasons(self):
        node = "tests/test_节点.py::test_名称[🚀 1]"
        log = f"\x1b[31mFAILED {node}\x1b[0m - password=private\n".encode()
        with tempfile.TemporaryDirectory() as tmp:
            first, second = Path(tmp) / "第一.log", Path(tmp) / "second.log"
            first.write_bytes(log * 2 + b"\xff")
            second.write_bytes(log + LOG.encode())
            data = self.offline("--json", "--log", first, "--log", second)
            self.assertNotIn("private", data)
            summary = json.loads(data)
            self.assertEqual(summary["runs"], 2)
            self.assertEqual(summary["buckets"], {
                node: 2, "tests/test_one.py::test_alpha": 1, "tests/test_one.py::test_beta": 1,
            })
            first.write_text(data, encoding="utf-8")
            second.write_text(self.offline("--json", data=log), encoding="utf-8")
            rows = json.loads(self.offline("--json", "--trend", first, second))["trend"]
            self.assertEqual(rows[-1], {"id": node, "before": 2, "after": 1, "delta": -1})
            self.assertEqual([row["after"] for row in rows], [0, 0, 1])

    def test_empty_stdin_is_an_empty_run(self):
        self.assertEqual(json.loads(self.offline("--json")), {
            "tool": "ci-failure-clusters", "buckets": {}, "runs": 1, "runs_without_node_ids": 1, "exit_code": 0,
        })

    def test_invalid_log_bytes_and_tabs_do_not_corrupt_the_table(self):
        report = json.loads(self.offline("--json", data=b"ERROR tests/test_x.py::test_x[\xff\t1]\n"))
        self.assertEqual(report["buckets"], {"tests/test_x.py::test_x[�\t1]": 1})
        rows = CLUSTERS.trend(report, report)
        header, line = CLUSTERS.render_trend(rows).splitlines()
        self.assertEqual(line.count("\t"), header.count("\t"))
        self.assertTrue(line.startswith("1\t1\t+0\t"))

    def test_trend_accepts_actual_checker_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "inputs"
            root.mkdir()
            before, after = Path(tmp) / "before.json", Path(tmp) / "after.json"

            def snapshot(tool, target, dest, code):
                result = subprocess.run([sys.executable, str(ROOT / "scripts" / tool), "--json", target],
                                        capture_output=True, timeout=10, check=False)
                self.assertEqual((result.returncode, result.stderr), (code, b""))
                dest.write_bytes(result.stdout)

            path = root / "workflow.yml"
            path.write_text("jobs: {x: {steps: [{run: pytest}]}}", encoding="utf-8")
            snapshot("check_step_timeouts.py", path, before, 1)
            path.write_text("jobs: {x: {steps: [{run: echo}]}}", encoding="utf-8")
            snapshot("check_step_timeouts.py", path, after, 1)
            self.assertEqual(self.offline("--trend", before, after),
                             "before\tafter\tdelta\tcluster\n0\t1\t+1\tno_steps\n1\t0\t-1\ttimeout_reference\n")
            snapshot("check_core_breakage.py", root, before, 0)
            mismatch = self.offline("--json", "--trend", before, after, code=2)
            self.assertEqual(json.loads(mismatch)["exit_code"], 2)
            snapshot("check_core_breakage.py", root, after, 0)
            self.assertEqual(json.loads(self.offline("--json", "--trend", before, after))["trend"], [])

    def test_rejects_invalid_snapshots_and_missing_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "snapshot"
            self.assertEqual(json.loads(self.offline("--json", "--log", path, code=2))["exit_code"], 2)
            for content in ("", "[]", '{"tool":"check_core_breakage","buckets":{"input_error":1}}',
                            '{"tool":"check_step_timeouts","buckets":{"timeout_value":true}}'):
                with self.subTest(content=content):
                    path.write_text(content, encoding="utf-8")
                    self.offline("--json", "--trend", path, path, code=2)

    def test_default_keeps_live_text_output(self):
        def gh(args):
            self.assertEqual(args[:2], ["run", "list"])
            return "[]"

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(CLUSTERS.main([], gh=gh), 0)
        self.assertEqual(output.getvalue(), "runs 0\npytest_jobs 0\njobs_without_node_ids 0\nlog_errors 0\n")

    def test_node_ids_and_reasons_come_from_the_log(self):
        self.assertEqual(CLUSTERS.ci_check_failures.node_ids(LOG), [
            "tests/test_one.py::test_alpha",
            "tests/test_one.py::test_beta",
        ])
        self.assertEqual(
            CLUSTERS.reason_for(LOG, "tests/test_one.py::test_alpha"),
            "AssertionError: assert 1 == 0",
        )
        self.assertEqual(CLUSTERS.reason_for(LOG, "tests/test_one.py::test_missing"), "")

    def test_secret_reasons_are_not_printed(self):
        text = "FAILED tests/test_one.py::test_alpha - token=should-not-appear\n"
        self.assertEqual(CLUSTERS.reason_for(text, "tests/test_one.py::test_alpha"), "redacted")

    def test_counts_are_per_run_and_rerun_success_is_a_flake(self):
        records = [
            {"run_id": 1, "yueops_sha": "a" * 40, "nodeids": [
                "tests/test_one.py::test_alpha", "tests/test_one.py::test_beta"], "reasons": {}},
            {"run_id": 1, "yueops_sha": "a" * 40, "nodeids": [
                "tests/test_one.py::test_alpha"], "reasons": {}},
            {"run_id": 2, "yueops_sha": "b" * 40, "nodeids": [
                "tests/test_one.py::test_alpha"], "reasons": {}},
        ]
        per_run = {}
        for record in records:
            bucket = per_run.setdefault(record["run_id"], {
                "run_id": record["run_id"], "yueops_sha": record["yueops_sha"],
                "nodeids": [], "reasons": {},
            })
            for nodeid in record["nodeids"]:
                if nodeid not in bucket["nodeids"]:
                    bucket["nodeids"].append(nodeid)
        rows = CLUSTERS.cluster(list(per_run.values()))
        self.assertEqual(rows[0]["id"], "tests/test_one.py::test_alpha")
        self.assertEqual(rows[0]["count"], 2)
        self.assertEqual(CLUSTERS.classify(rows[0], {"a" * 40, "b" * 40}), "flake")
        self.assertEqual(CLUSTERS.classify(rows[0], set()), "real")
        self.assertEqual(CLUSTERS.classify(rows[1], {"a" * 40}), "flake")
        self.assertEqual(CLUSTERS.classify(rows[1], {"c" * 40}), "real")

    def test_only_pytest_steps_are_selected(self):
        jobs = [
            {"conclusion": "failure"},
            {"conclusion": "failure", "steps": None},
            {"conclusion": "failure", "steps": {"name": "bad"}},
            {"conclusion": "failure", "steps": [None, "bad"]},
            {"conclusion": "failure", "name": "validate-yueops-ordinary-000", "steps": [
                {"name": "Execute owned Ops pytest selection", "conclusion": "failure"}]},
            {"conclusion": "failure", "name": "validate-yueops-ordinary-001", "steps": [
                {"name": "Validate native-node cross-repository contract", "conclusion": "failure"}]},
            {"conclusion": "success", "name": "select-yue-bot", "steps": [
                {"name": "Run service-owned pytest selection", "conclusion": "success"}]},
        ]
        selected = CLUSTERS.failed_pytest_jobs(jobs)
        self.assertEqual([job["name"] for job in selected], ["validate-yueops-ordinary-000"])

    def test_empty_logs_are_counted_separately_from_download_errors(self):
        def gh(args):
            if args[:2] == ["run", "list"]:
                return '[{"databaseId": 42}]'
            if args[0] == "api":
                return """{"jobs":[{"id":1,"conclusion":"failure","steps":[
                    {"name":"Validate yueops backend","conclusion":"failure"}]}]}"""
            self.assertIn("--log-failed", args)
            return "  \n"

        records, stats = CLUSTERS.collect(gh, "repo", "workflow", 1)
        self.assertEqual(records[0]["nodeids"], [])
        self.assertEqual(stats, {"runs": 1, "pytest_jobs": 1, "jobs_without_node_ids": 1, "log_errors": 0})
        self.assertEqual(CLUSTERS.cluster(records), [])

    def test_yueops_sha_comes_from_the_dispatch_title(self):
        title = "Build & publish images yueops " + "ab" * 20 + " [nonce:ec27d9f13cba4664bc1a1bcc006d41b4]"
        self.assertEqual(CLUSTERS.yueops_sha(title), "ab" * 20)
        self.assertEqual(CLUSTERS.yueops_sha("Build & publish images yueboard " + "cd" * 20), "")
