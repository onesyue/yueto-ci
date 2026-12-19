"""合并审计和失败聚类的离线命令行回归测试。"""

import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


def load_script(name):
    path = Path(__file__).with_name(name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


clusters = load_script("ci-failure-clusters")
hygiene = load_script("merge-hygiene-audit")
SHA = "a" * 40
NODE = "tests/test_示例.py::test_结果[中文]"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("离线测试不应调用外部命令")

    monkeypatch.setattr(subprocess, "run", unexpected)


def fake_gh(logs):
    def gh(args):
        if args[:2] == ["run", "list"]:
            if "success" in args:
                return json.dumps([{"displayTitle": "yueops " + SHA}])
            return json.dumps(
                [
                    {
                        "databaseId": i,
                        "displayTitle": "yueops " + (SHA if i == 1 else "b" * 40),
                    }
                    for i in logs
                ]
            )
        if args[0] == "api":
            run = int(args[1].split("/")[-2])
            step = {"name": clusters.PYTEST_STEPS[0], "conclusion": "failure"}
            return json.dumps(
                {
                    "jobs": [
                        {"id": job, "conclusion": "failure", "steps": [step]}
                        for job in logs[run]
                    ]
                }
            )
        assert args[:2] == ["run", "view"]
        job = int(args[args.index("--job") + 1])
        log = next(batch[job] for batch in logs.values() if job in batch)
        if isinstance(log, Exception):
            raise log
        return log

    return gh


def test_cluster_default_and_json(capsys):
    log = f"\x1b[31mFAILED {NODE} - 断言失败\x1b[0m"
    gh = fake_gh({1: {11: log, 12: log}, 2: {21: "", 22: "FAILED tests/broken.py::"}})
    assert clusters.main([], gh) == 0
    assert capsys.readouterr().out == (
        "runs 2\npytest_jobs 4\njobs_without_node_ids 2\nlog_errors 0\n"
        f"1\tflake\t{NODE}\t断言失败\n"
    )
    assert clusters.main(["--json"], gh) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["complete"] is True
    assert report["stats"] == {
        "runs": 2,
        "pytest_jobs": 4,
        "jobs_without_node_ids": 2,
        "log_errors": 0,
    }
    assert report["cluster_counts"] == {"total": 1, "real": 0, "flake": 1}
    assert report["top_signatures"] == [{"id": NODE, "count": 1, "kind": "flake"}]


def test_cluster_ties_are_independent_of_shard_and_run_order(capsys):
    records = [
        {"run_id": run, "nodeids": [NODE], "yueops_sha": sha, "reasons": {NODE: reason}}
        for run, sha, reason in [(2, "b", "z"), (1, "a", "b"), (1, "a", "a")]
    ]
    rows = clusters.cluster(records)
    assert rows == clusters.cluster(records[::-1])
    assert rows == [
        {
            "id": NODE,
            "count": 2,
            "runs": [1, 2],
            "yueops_shas": ["a", "b"],
            "reason": "a",
        }
    ]
    nodes = [f"tests/t.py::test_{i:02}" for i in range(12)]
    log = "\n".join(f"FAILED {node} - 错误" for node in reversed(nodes))
    assert (
        clusters.main(
            ["--json"], fake_gh({1: {11: log}, 2: {21: f"FAILED {nodes[-1]}"}})
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["cluster_counts"] == {"total": 12, "real": 1, "flake": 11}
    assert [item["id"] for item in report["top_signatures"]] == [nodes[-1], *nodes[:9]]


@pytest.mark.parametrize(
    "payload", ["", '[]\n{"token":"不应回显"', "null", "[null]", "[{}]"]
)
def test_invalid_run_data_is_not_a_clean_report(payload, capsys):
    assert clusters.main(["--json"], lambda args: payload) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["complete"] is False
    assert not captured.err and "不应回显" not in captured.out


@pytest.mark.parametrize(
    "jobs", [None, [None], [{}], [{"conclusion": "failure", "steps": [42]}]]
)
def test_invalid_job_data_is_not_a_clean_report(jobs, capsys):
    def gh(args):
        if args[0] == "api":
            return json.dumps({"jobs": jobs})
        return '[{"databaseId":1}]'

    assert clusters.main(["--json"], gh) == 1
    assert json.loads(capsys.readouterr().out)["complete"] is False


def test_truncated_utf8_and_command_errors(monkeypatch, capsys):
    def run(args, **kwargs):
        raw = f"FAILED {NODE} - 断言失败".encode() + b"\xe4\xb8"
        return subprocess.CompletedProcess(
            args, 0, raw.decode(kwargs["encoding"], kwargs["errors"])
        )

    monkeypatch.setattr(subprocess, "run", run)
    log = clusters.gh_exec(["run", "view", "--log-failed"])
    assert clusters.reason_for(log, NODE) == "断言失败\ufffd"
    error = subprocess.CompletedProcess([], 1, "", "不应回显")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: error)
    assert clusters.main([]) == 1
    captured = capsys.readouterr()
    assert not captured.out and captured.err and "不应回显" not in captured.err
    assert clusters.main(["--json", "--limit", "0"]) == 2
    assert json.loads(capsys.readouterr().out)["complete"] is False


def test_empty_runs_and_inaccessible_log(capsys):
    assert clusters.main(["--json"], fake_gh({})) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["top_signatures"] == [] and report["cluster_counts"]["total"] == 0
    assert clusters.main(["--json"], fake_gh({1: {1: RuntimeError("不应回显")}})) == 0
    text = capsys.readouterr().out
    assert "不应回显" not in text
    report = json.loads(text)
    assert not report["complete"] and report["stats"]["log_errors"] == 1


def test_partial_job_page_is_marked_incomplete(capsys):
    def gh(args):
        if args[0] == "api":
            return '{"total_count":2,"jobs":[{"conclusion":"success"}]}'
        return "[]" if "success" in args else '[{"databaseId":1}]'

    assert clusters.main(["--json"], gh) == 0
    report = json.loads(capsys.readouterr().out)
    assert not report["complete"] and report["stats"]["truncated_runs"] == 1


@pytest.mark.parametrize("args", [[], ["--json"]])
def test_credentials_in_log_never_reach_output(args, capsys):
    log = (
        "FAILED tests/t.py::test_登录[api_key=不应回显] - 错误\n"
        "FAILED tests/t.py::test_登录[Basic dummyValue] - Basic dummyValue\n"
        f"FAILED {NODE} - ghp_不应回显"
    )
    assert clusters.main(args, fake_gh({1: {1: log}})) == 0
    captured = capsys.readouterr()
    assert "不应回显" not in captured.out + captured.err
    assert "dummyValue" not in captured.out + captured.err
    assert NODE in captured.out


def run_audit(monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", ["audit", "--repos", "yueops", *args])
    code = hygiene.main()
    captured = capsys.readouterr()
    assert not captured.err
    return code, json.loads(captured.out)


@pytest.fixture
def merged_pr():
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    return {
        "number": 1,
        "head": {"sha": SHA},
        "merged_at": stamp,
        "updated_at": stamp,
        "merge_commit_sha": "b" * 40,
        "html_url": "https://github.com/onesyue/yueops/pull/1",
    }


def test_clean_merges_count_only_in_new_summary(monkeypatch, capsys, merged_pr):
    monkeypatch.setattr(hygiene, "api", lambda endpoint: [merged_pr])
    monkeypatch.setattr(hygiene, "merged_findings", lambda *args: [])
    assert run_audit(monkeypatch, capsys, "--format", "json") == (
        0,
        {
            "schema": 2,
            "complete": True,
            "findings": [],
            "accepted_history": 0,
            "unregistered": 0,
        },
    )
    code, report = run_audit(monkeypatch, capsys, "--json")
    assert code == 0 and report["complete"]
    assert report["summary"] == {
        "total": 1,
        "passed": 1,
        "failed": 0,
        "accepted_history": 0,
        "indirect_merge": 0,
    }


def test_accepted_indirect_and_premerge_are_distinct(monkeypatch, capsys):
    row = {
        "repo": "yueops",
        "pr": 1,
        "head": SHA,
        "merged_at": "2026-01-01T00:00:00Z",
        "findings": ["检查失败", "缺失证据"],
    }
    entry = {"findings": row["findings"], "reason": "不应回显"}
    accepted = {("yueops", 1, SHA): entry}
    monkeypatch.setattr(
        hygiene, "baseline", lambda path: (datetime.now(timezone.utc), accepted)
    )
    indirect = dict(row, pr=2, findings=[], indirect_merge={"direct_pr": 3})
    monkeypatch.setattr(hygiene, "audit", lambda *args, **kwargs: [row, indirect])
    candidate = dict(row, pr=4, merged_at=None)
    monkeypatch.setattr(hygiene, "premerge", lambda *args: candidate)
    code, report = run_audit(
        monkeypatch,
        capsys,
        "--json",
        "--baseline",
        "fixture",
        "--premerge",
        "yueops",
        "4",
    )
    assert code == 1 and report["complete"]
    assert "不应回显" not in str(report)
    assert report["summary"] == {
        "total": 3,
        "passed": 0,
        "failed": 1,
        "accepted_history": 1,
        "indirect_merge": 1,
    }


@pytest.mark.parametrize(
    "payload", [[None], [{}], [{"merged_at": 42}], [{"merged_at": False}]]
)
def test_invalid_pull_evidence_is_incomplete(monkeypatch, capsys, payload):
    monkeypatch.setattr(hygiene, "api", lambda endpoint: payload)
    code, report = run_audit(monkeypatch, capsys, "--json")
    assert code == 2 and not report["complete"]
    assert "summary" not in report


def test_invalid_git_commit_evidence(monkeypatch, capsys, merged_pr):
    def api(endpoint):
        if "/git/commits/" in endpoint:
            return {
                "sha": "b" * 40,
                "parents": [],
                "verification": {"verified": "不应回显"},
            }
        return [merged_pr]

    monkeypatch.setattr(hygiene, "api", api)
    code, report = run_audit(monkeypatch, capsys, "--json")
    assert code == 2 and not report["complete"] and "不应回显" not in str(report)


@pytest.mark.parametrize("args", [[], ["--format", "json"], ["--json"]])
def test_legacy_output_redaction_preserves_verdict(monkeypatch, capsys, args):
    row = {
        "repo": "yueops",
        "pr": 1,
        "head": SHA,
        "merged_at": "2026-01-01T00:00:00Z",
        "url": "https://user:不应回显@example.org",
        "findings": ["check:token=不应回显"],
    }
    entry = {"findings": row["findings"], "reason": "Basic dummyValue"}
    accepted = {("yueops", 1, SHA): entry}
    monkeypatch.setattr(
        hygiene, "baseline", lambda path: (datetime.now(timezone.utc), accepted)
    )
    monkeypatch.setattr(hygiene, "audit", lambda *a, **kw: [row])
    monkeypatch.setattr(sys, "argv", ["audit", "--baseline", "fixture", *args])
    assert hygiene.main() == 0
    captured = capsys.readouterr()
    output = json.loads(captured.out) if args else captured.out
    assert "不应回显" not in str(output) + captured.err
    assert "dummyValue" not in str(output) + captured.err


def test_truncated_jsonl_response_does_not_leak(monkeypatch, capsys):
    body = 'HTTP/2 200 OK\r\n\r\n[]\n{"password":"不应回显"'
    monkeypatch.setattr(hygiene, "read_cache", lambda path: None)
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 0, body)
    )
    code, report = run_audit(monkeypatch, capsys, "--json")
    assert code == 2 and not report["complete"]
    assert "不应回显" not in str(report)
