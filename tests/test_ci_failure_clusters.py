"""Cluster failing pytest ids from fixture logs without calling gh."""

import contextlib
import importlib.util
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "ci_failure_clusters", ROOT / "scripts/ci-failure-clusters.py")
assert SPEC and SPEC.loader
CLUSTERS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CLUSTERS)

LOG = """
validate	step	2026-11-26T00:00:00.0000000Z FAILED tests/test_one.py::test_alpha - AssertionError: assert 1 == 0
validate	step	2026-11-26T00:00:00.0000001Z FAILED tests/test_one.py::test_beta - NameError: name 'MISSING' is not defined
validate	step	2026-11-26T00:00:00.0000002Z PASSED tests/test_one.py::test_ok
"""


def fixture_gh(logs):
    def gh(args):
        if args[:2] == ["run", "list"]:
            if "success" in args:
                return "[]"
            return json.dumps([{"databaseId": run} for run in dict.fromkeys(job // 10 for job in logs)])
        if args[0] == "api":
            run = int(args[1].split("/")[-2])
            step = {"name": CLUSTERS.PYTEST_STEPS[0], "conclusion": "failure"}
            return json.dumps({"jobs": [
                {"id": job, "conclusion": "failure", "steps": [step]} for job in logs if job // 10 == run
            ]})
        return logs[int(args[args.index("--job") + 1])]

    return gh


class FailureClusterTest(unittest.TestCase):
    def invoke(self, gh, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = CLUSTERS.main(list(argv), gh=gh)
        return code, out.getvalue(), err.getvalue()

    def test_normalization_preserves_meaningful_values_and_is_idempotent(self):
        for line in (
            "\x1b[31m2026-12-20T11:45:02.123Z\x1b[0m 超时 localhost:32768 /tmp/pytest-1/a 0xABCDEF abcd123",
            "[2026-12-21 07:30:12+08:00] 超时 localhost:65535 /private/var/tmp/x 0x42 " + "a" * 40,
            r"09:00:00.123 超时 localhost:49999 C:\Users\ci\AppData\Local\Temp\x 0Xfa " + "B" * 64,
        ):
            with self.subTest(line=line):
                normalized = CLUSTERS.normalize_log_line(line)
                self.assertEqual(normalized, "超时 localhost:<port> <tmp> <hex> <hex>")
                self.assertEqual(CLUSTERS.normalize_log_line(normalized), normalized)
        stable = "assert 12345678 != 404 localhost:8080 localhost:65536 /repo/tmp/test.py:40000 rows:50000 café 🚀"
        self.assertEqual(CLUSTERS.normalize_log_line(stable), stable)
        self.assertEqual(CLUSTERS.normalize_log_line("port=53482 at 12:13:14Z"), "port=<port> at <time>")
        self.assertEqual(CLUSTERS.normalize_log_line("127.0.0.1:54321 [::1]:44555"), "127.0.0.1:<port> [::1]:<port>")
        for path in ("/home/runner/work/_temp/a.sh", r"D:\a\_temp\b.ps1", "/var/folders/ab/cd/T/pytest/a"):
            self.assertEqual(CLUSTERS.normalize_log_line(path), "<tmp>")

    def test_clock_prefix_does_not_hide_assertions_or_bypass_redaction(self):
        node = "tests/test.py::test_x[localhost:40000]"
        line = f"FAILED {node} - 09:00:00 AssertionError: 404"
        self.assertEqual(CLUSTERS.reason_for(line, node), "AssertionError: 404")
        self.assertEqual(CLUSTERS.parse_log(line)[1], {"assertion"})
        self.assertEqual(CLUSTERS.reason_for(line + " token=hidden", node), "redacted")
        self.assertEqual(CLUSTERS.reason_for(line + " 2001:db8::1", node), "redacted")

    def test_normalized_parameters_group_shards_and_keep_distinct_cases(self):
        records = []
        for run, port, accent in [(2, 50111, "e\u0301"), (1, 40222, "é"), (1, 40223, "é")]:
            log = (
                f"\ufeff[2026-12-21T10:20:30Z] FAILED tests/示例.py::test_x[caf{accent},localhost:{port}]"
                f" - AssertionError: /tmp/{'a' * 170}{port} 0x{port} 尾部\n"
                "ERROR tests/示例.py::test_x[中文,localhost:443] - TimeoutError\n"
            )
            reasons, causes = CLUSTERS.parse_log(log)
            self.assertEqual(causes, {"assertion", "timeout"})
            records.append({"run_id": run, "nodeids": list(reasons), "reasons": reasons})
        rows = CLUSTERS.cluster(records)
        self.assertEqual(rows, CLUSTERS.cluster(records[::-1]))
        self.assertEqual([row["count"] for row in rows], [2, 2])
        self.assertEqual(rows[0]["id"], "tests/示例.py::test_x[café,localhost:<port>]")
        self.assertEqual(rows[0]["reason"], "AssertionError: <tmp> <hex> 尾部")
        self.assertEqual(rows[1]["id"], "tests/示例.py::test_x[中文,localhost:443]")

    def test_sensitive_parameters_stay_hidden_after_normalization(self):
        log = "\n".join(
            f"FAILED tests/check.py::test_{case}[127.0.0.1:{port}] - /tmp/token=private-marker 有误"
            for case, port in (("x", 49000), ("x", 50000), ("y", 49000))
        )
        reasons, _ = CLUSTERS.parse_log(log)
        self.assertEqual(len(reasons), 2)
        for node, reason in reasons.items():
            self.assertEqual(CLUSTERS.ci_check_failures.display_node(node), "tests/[已隐藏]")
            self.assertEqual(reason, "redacted")

    def test_top_summary_ranks_deduplicated_runs_without_truncating_totals(self):
        node = "tests/x.py::test_z[私有|字段]"
        logs = {
            21: f"FAILED {node} - AssertionError: private-marker\nERROR tests/x.py::test_b",
            11: f"FAILED {node} - AssertionError: private-marker\nERROR tests/x.py::test_a",
            12: "ERROR tests/x.py::test_a",
        }
        expected = [
            {"node_hash": CLUSTERS.ci_check_failures.node_hash(name), "count": len(runs),
             "classification": "real", "runs": runs}
            for name, runs in [(node, [1, 2]), ("tests/x.py::test_a", [1])]
        ]
        gh = fixture_gh(logs)
        code, out, err = self.invoke(gh, "--summary", "json", "--top", "2")
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual(result["stats"]["clusters"], 3)
        self.assertEqual(result["stats"]["recurring_clusters"], 1)
        self.assertEqual(result["clusters"], expected)
        self.assertEqual(len(json.loads(self.invoke(gh, "--json", "--top", "1")[1])["clusters"]), 1)
        code, md, err = self.invoke(gh, "--summary", "markdown", "--top", "2")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("测试失败项 3 个", md)
        self.assertIn("断言失败 2 次", md)
        self.assertIn("测试任务 3 个", md)
        self.assertIn("| 1 |", md)
        self.assertIn("| 2 | 待确认 | 1、2 |", md)
        self.assertLess(md.index(expected[0]["node_hash"]), md.index(expected[1]["node_hash"]))
        self.assertNotIn(CLUSTERS.ci_check_failures.node_hash("tests/x.py::test_b"), md)
        for raw in ("tests/", "私有", "private-marker", "AssertionError"):
            self.assertNotIn(raw, out + md)
        reversed_gh = fixture_gh(dict(reversed(list(logs.items()))))
        for fmt, output in (("json", out), ("markdown", md)):
            self.assertEqual(self.invoke(reversed_gh, "--summary", fmt, "--top", "2"), (0, output, ""))
        text = self.invoke(gh, "--summary", "text", "--top-n", "1")[1]
        self.assertIn(expected[0]["node_hash"], text)
        self.assertNotIn(expected[1]["node_hash"], text)
        self.assertNotIn("test_a", self.invoke(gh, "--top", "1")[1])

    def test_top_must_be_positive_before_query(self):
        for value in ("0", "-1", "invalid"):
            code, out, err = self.invoke(lambda _: self.fail("unexpected query"), "--json", "--top", value)
            self.assertEqual((code, err), (2, ""))
            self.assertFalse(json.loads(out)["ok"])

    def test_empty_logs_and_invalid_unicode_do_not_hide_good_jobs(self):
        gh = fixture_gh({11: "", 12: " \n\x1b[0m", 13: None, 14: "FAILED tests/示例.py::test_好 - \ud800"})
        code, out, err = self.invoke(gh, "--summary", "json", "--top", "10")
        self.assertEqual((code, err), (0, ""))
        stats = json.loads(out)["stats"]
        self.assertEqual((stats["clusters"], stats["jobs_without_node_ids"], stats["log_errors"]), (1, 2, 1))
        self.assertIn("tests/示例.py::test_好\tredacted", self.invoke(gh)[1])
        code, md, err = self.invoke(fixture_gh({}), "--summary", "markdown")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("暂无失败聚类", md)
        self.assertEqual(json.loads(self.invoke(fixture_gh({}), "--summary", "json", "--top", "1")[1])["clusters"], [])

    def test_malformed_json_returns_sanitized_errors(self):
        for bad in ("", "[", '{"private-marker":', "[" * 3000 + "]" * 3000,
                    '[{"databaseId":1,"url":1e999}]', '[{"databaseId":1,"url":{}}]'):
            with self.subTest(bad=bad[:40]):
                code, out, err = self.invoke(lambda _, response=bad: response, "--json", "--top", "1")
                self.assertEqual((code, err), (1, ""))
                self.assertFalse(json.loads(out)["ok"])
                self.assertNotIn("private-marker", out)

    def test_metadata_and_job_logs_use_separate_decoding_policies(self):
        seen = []

        class Process:
            def __init__(self, stdout):
                self.stdout = stdout
                self.returncode = 0

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_popen(args, **kwargs):
            seen.append(kwargs)
            data = "\ufeff[]" if "list" in args else "log"
            return Process(io.StringIO(data))

        with patch.object(CLUSTERS.subprocess, "Popen", side_effect=fake_popen):
            self.assertEqual(CLUSTERS._json_loads(CLUSTERS.gh_exec(["run", "list"])), [])
            self.assertEqual(seen[-1]["encoding"], "utf-8")
            self.assertEqual(seen[-1]["errors"], "strict")
            self.assertEqual(CLUSTERS.gh_exec(["run", "view", "--log-failed"]), "log")
            self.assertEqual(seen[-1]["encoding"], "utf-8")
            self.assertEqual(seen[-1]["errors"], "replace")

    def test_summary_deduplicates_shards_and_orders_causes_independently_of_api_order(self):
        logs = {
            11: LOG,
            12: "FAILED tests/test_one.py::test_alpha - AssertionError: sample\n",
            13: "::error::ADMISSION_REJECTED: skip baseline rejects the head: private-marker",
            21: "ERROR tests/test_one.py::test_alpha - AssertionError: second\n",
            22: "unrecognized log",
            23: None,
        }
        runs = [{"databaseId": i, "displayTitle": "yueops " + "a" * 40} for i in (1, 2)]

        def gh(args):
            if args[:2] == ["run", "list"]:
                return json.dumps(runs)
            if args[0] == "api":
                run = int(args[1].split("/")[-2])
                return json.dumps({"jobs": [
                    {"id": job, "conclusion": "failure", "steps": [
                        {"name": "Plan complete Ops jobs before collection" if job == 13 else CLUSTERS.PYTEST_STEPS[0],
                         "conclusion": "failure"}]}
                    for job in logs if job // 10 == run]})
            self.assertEqual(args[:2], ["run", "view"])
            content = logs[int(args[args.index("--job") + 1])]
            if content is None:
                raise RuntimeError("private-marker")
            return content

        expected = {
            "status": "completed",
            "stats": {"runs": 2, "pytest_jobs": 5, "admission_jobs": 1, "jobs_without_node_ids": 1, "log_errors": 1,
                      "clusters": 2, "recurring_clusters": 1, "flakes": 2},
            "causes": [{"cause": key, "count": count} for key, count in (
                ("assertion", 2), ("log_error", 1), ("name", 1), ("skip_baseline", 1), ("unparsed", 1))],
        }
        encoded = json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n"
        records, _ = CLUSTERS.collect(gh, "fixture", "fixture", 2)
        self.assertEqual(json.loads(json.dumps(records))[0]["causes"], ["assertion", "name"])
        legacy = self.invoke(gh)
        self.assertEqual((legacy[0], legacy[2]), (0, ""))
        self.assertTrue(legacy[1].startswith("runs 2\npytest_jobs 5\njobs_without_node_ids 1\nlog_errors 1\n"))
        self.assertIn("2\tflake\ttests/test_one.py::test_alpha\tAssertionError: assert 1 == 0\n", legacy[1])
        for _ in range(2):
            self.assertEqual(self.invoke(gh, "--summary", "json"), (0, encoded, ""))
            code, human, err = self.invoke(gh, "--summary", "text")
            self.assertEqual((code, err), (0, ""))
            self.assertIn("重复 1 个", human)
            self.assertIn("断言失败 2 次", human)
            self.assertNotIn("private-marker", human)
            self.assertNotIn("tests/", human)
            self.assertEqual(self.invoke(gh), legacy)
            runs.reverse()
            logs = dict(reversed(list(logs.items())))

    def test_invalid_metadata_is_a_sanitized_input_error(self):
        valid = '[{"databaseId":1}]'
        failures = [
            [bad] for bad in (None, "private-marker", "null", "{}", "[false]", "[{}]",
                               '[{"databaseId":true}]', '[{"databaseId":-1}]',
                               '[{"databaseId":1,"databaseId":2}]', '[{"databaseId":1,"url":NaN}]')
        ]
        failures += [[valid, bad] for bad in (
            "{}", '{"jobs":null}', "[null]", "[{}]", '[{"conclusion":"failure","steps":[null]}]',
            '[{"conclusion":"failure","steps":[{}]}]',
            json.dumps([{"conclusion": "failure", "steps": [
                {"name": CLUSTERS.PYTEST_STEPS[0], "conclusion": "failure"}]}]),
        )]
        failures += [["[]", "{}"], ["[]", "private-marker"]]
        for responses in failures:
            with self.subTest(responses=responses):
                replies = iter(responses)
                code, out, err = self.invoke(lambda _, it=replies: next(it), "--summary", "json")
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(err)
                self.assertNotIn("private-marker", err)
        for argv in (["--limit", "51"], ["--success-limit", "-1"]):
            self.assertEqual(self.invoke(lambda _: self.fail("unexpected query"), *argv)[0], 2)
        with self.assertRaises(ValueError):
            CLUSTERS.gh_exec(["run"])

    def test_empty_and_missing_evidence_never_create_flakes(self):
        code, out, err = self.invoke(lambda _: "[]", "--summary", "json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["causes"], [])
        records = [{"run_id": 2, "nodeids": ["a"], "yueops_sha": "b" * 40},
                   {"run_id": 1, "nodeids": ["a", "a"], "reasons": None}]
        row, = CLUSTERS.cluster(records)
        self.assertEqual(row["runs"], [1, 2])
        self.assertEqual(row["count"], 2)
        self.assertEqual(CLUSTERS.classify(row, {"b" * 40}), "real")

    def test_log_prefix_parameters_errors_and_deterministic_examples(self):
        node = "tests/test_sample.py::test_case[Z - two words]"
        spaced = "tests/with spaces/test_cases.py::A::test_case[task-completed]"
        self.assertEqual(CLUSTERS.ci_check_failures.node_ids(f"FAILED {spaced} - reason"), [spaced])
        lines = [
            f"XFAILED {node} - ignored", "NOTERROR tests/bad.py", "FAILED tests/",
            "FAILED tests/test_case.py::test_unclosed[",
            f"job\tstep\t2026-12-01T01:02:03Z \x1b[31mERROR\x1b[0m {node} - TimeoutError: sample",
            f"FAILED {node} - ImportError: sample",
        ]
        text = "\n".join(lines)
        self.assertEqual(CLUSTERS.ci_check_failures.node_ids(text), [node])
        self.assertEqual(CLUSTERS.parse_log(text), ({node: "ImportError: sample"}, {"timeout", "import"}))
        self.assertEqual(CLUSTERS.parse_log(text), CLUSTERS.parse_log("\n".join(reversed(lines))))
        self.assertEqual(CLUSTERS.parse_log("##[error]ADMISSION_ERROR: detail")[1], {"input"})

    def test_untrusted_diagnostics_and_unreadable_input(self):
        helper = CLUSTERS.ci_check_failures
        payload = '{"password":"private-marker"}'
        log = f"ERROR tests/case.py::test_x[{payload}] - {payload}\nfile.go:1:2: {payload}"
        self.assertEqual(helper.failure_ids(log, "yueboard"), ["tests/[已隐藏]", "go-test:[已隐藏]"])
        records = []
        for run, text in enumerate([log, log.replace("test_x", "test_y")], start=1):
            reasons, _ = CLUSTERS.parse_log(text)
            self.assertEqual(list(reasons.values()), ["redacted"])
            records.append({"run_id": run, "nodeids": list(reasons), "reasons": reasons})
        rows = CLUSTERS.cluster(records)
        self.assertEqual([row["count"] for row in rows], [1, 1])
        stats = {"runs": 2, "pytest_jobs": 2, "jobs_without_node_ids": 0, "log_errors": 0}
        self.assertEqual(CLUSTERS.render(rows, stats, set()).count("tests/[已隐藏]\tredacted\n"), 2)
        with patch("sys.stdin") as stream, contextlib.redirect_stderr(io.StringIO()) as err:
            stream.read.side_effect = OSError("private-marker")
            self.assertEqual(helper.main(), 2)
            self.assertNotIn("private-marker", err.getvalue())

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
            {"conclusion": "failure", "name": "validate-yueops-ordinary-000", "steps": [
                {"name": "Execute owned Ops pytest selection", "conclusion": "failure"}]},
            {"conclusion": "failure", "name": "validate-yueops-ordinary-001", "steps": [
                {"name": "Validate native-node cross-repository contract", "conclusion": "failure"}]},
            {"conclusion": "success", "name": "select-yue-bot", "steps": [
                {"name": "Run service-owned pytest selection", "conclusion": "success"}]},
        ]
        selected = CLUSTERS.failed_pytest_jobs(jobs)
        self.assertEqual([job["name"] for job in selected], ["validate-yueops-ordinary-000"])

    def test_yueops_sha_comes_from_the_dispatch_title(self):
        title = "Build & publish images yueops " + "ab" * 20 + " [nonce:ec27d9f13cba4664bc1a1bcc006d41b4]"
        self.assertEqual(CLUSTERS.yueops_sha(title), "ab" * 20)
        self.assertEqual(CLUSTERS.yueops_sha("Build & publish images yueboard " + "cd" * 20), "")
