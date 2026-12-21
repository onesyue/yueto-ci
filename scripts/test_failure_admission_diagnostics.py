"""Offline contracts for failure logs, cluster reports and admission summaries."""

import hashlib
import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

PRIVATE = "private-fixture-detail"
TITLE = "yueops " + "a" * 40 + " " + PRIVATE


def load_script(name):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).with_name(name + ".py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


clusters = load_script("ci-failure-clusters")
failures = clusters.ci_check_failures
admission = load_script("admission-precheck")


def read_json(capsys):
    out, err = capsys.readouterr()
    assert PRIVATE not in out + err
    assert len(out.splitlines()) == 1
    return json.loads(out), out, err


def fixture_gh(logs, reverse=False):
    def gh(args):
        if args[:2] == ["run", "list"]:
            if "success" in args:
                return json.dumps([{"displayTitle": TITLE}])
            runs = sorted({job // 10 for job in logs}, reverse=reverse)
            return json.dumps(
                [{"databaseId": run, "displayTitle": TITLE} for run in runs]
            )
        if args[0] == "api":
            run = int(args[1].split("/")[-2])
            step = {"name": clusters.PYTEST_STEPS[0], "conclusion": "failure"}
            jobs = [
                {"id": job, "name": PRIVATE, "conclusion": "failure", "steps": [step]}
                for job in sorted(logs, reverse=reverse)
                if job // 10 == run
            ]
            return json.dumps({"jobs": jobs})
        assert args[:2] == ["run", "view"]
        log = logs[int(args[args.index("--job") + 1])]
        if isinstance(log, Exception):
            raise log
        return log

    return gh


def test_failure_clusters_deduplicate_shards_and_hide_all_log_fields(capsys):
    node = f"tests/check.py::test_case[{PRIVATE}]"
    other = "tests/check.py::test_other"
    logs = {
        11: f"FAILED {node} - AssertionError: {PRIVATE}\nERROR {other}",
        12: f"ERROR {node} - TimeoutError",
        21: f"FAILED {node}",
    }
    outputs = []
    for reverse in (False, True):
        assert clusters.main(["--json"], gh=fixture_gh(logs, reverse)) == 0
        result, out, err = read_json(capsys)
        assert not err and "tests/" not in out and "AssertionError" not in out
        assert result["ok"] and result["stats"]["pytest_jobs"] == 3
        assert result["clusters"] == [
            {
                "node_hash": hashlib.sha256(name.encode()).hexdigest(),
                "classification": "flake",
                "count": len(runs),
                "runs": runs,
            }
            for name, runs in ((node, [1, 2]), (other, [1]))
        ]
        outputs.append(out)
    assert outputs[0] == outputs[1]


def test_failure_unreadable_jobs_do_not_hide_other_shards(capsys):
    logs = {
        11: None,
        12: OSError(PRIVATE),
        13: "",
        14: "FAILED tests/bad.py::",
        15: "ERROR tests/ok.py",
    }
    assert clusters.main(["--json"], gh=fixture_gh(logs)) == 0
    result, _, err = read_json(capsys)
    assert not err
    assert result["stats"] == {
        "runs": 1,
        "pytest_jobs": 5,
        "log_errors": 2,
        "jobs_without_node_ids": 2,
    }
    assert len(result["clusters"]) == 1


@pytest.mark.parametrize(
    "responses",
    [
        [""],
        ['[{"databaseId":1'],
        ['[{"databaseId":1,"databaseId":2}]'],
        ['[{"databaseId":true}]'],
        ['[{"databaseId":1,"displayTitle":{}}]'],
        ["[" * 3000 + "]" * 3000],
        ["[]", '[{"displayTitle":null}]'],
        ['[{"databaseId":1}]', '{"jobs":[null]}'],
        [PRIVATE],
    ],
)
def test_failure_bad_metadata_is_an_error_without_raw_details(capsys, responses):
    replies = iter(responses)
    assert clusters.main(["--json"], gh=lambda _: next(replies)) == 1
    result, _, err = read_json(capsys)
    assert not result["ok"] and result["error"] and not err


@pytest.mark.parametrize(
    "args", [["--limit", PRIVATE], ["--success-limit", "0"], ["--summary", "text"]]
)
def test_failure_argument_errors_never_query(capsys, args):
    assert (
        clusters.main(["--json", *args], gh=lambda _: pytest.fail("unexpected query"))
        == 2
    )
    result, _, err = read_json(capsys)
    assert not result["ok"] and not err


@pytest.mark.parametrize("entry", [clusters, admission, failures])
def test_failure_json_help_does_not_mix_usage_with_json(capsys, entry):
    assert entry.main(["--json", "--help"]) == 2
    result, _, err = read_json(capsys)
    assert not err and (result.get("status") == "error" or result.get("ok") is False)


@pytest.mark.parametrize("parameter", ["[", "]", "[1] - two"])
def test_failure_literal_bracket_parameters(parameter):
    node = f"tests/check.py::test_case[{parameter}]"
    assert failures.node_ids(f"FAILED {node} - AssertionError") == [node]


@pytest.mark.parametrize(
    "tail",
    [
        "",
        "broken",
        "case.py::",
        "case.py::test...",
        "case.py::test[",
        "case.py::test[x[1] - truncated",
    ],
)
def test_failure_truncated_nodes_are_not_clusters(tail):
    assert clusters.parse_log(f"FAILED tests/{tail}") == ({}, {"unparsed"})


def test_failure_keeps_complete_records_around_truncated_lines():
    node = "tests/with spaces/check.py::Test::test_case[x[1] - two]"
    log = (
        "FAILED tests/bad.py::test[\r\n"
        f"job\tstep\t2026-12-01T01:02:03Z \x1b[2K\x1b[31mERROR\x1b[0m {node} - ImportError: short\r\n"
        "ERROR tests/collection.py"
    )
    assert failures.node_ids(log) == [node, "tests/collection.py"]
    assert clusters.parse_log(log)[1] == {"import", "other"}


def test_failure_stdin_preserves_text_order_and_distinguishes_hidden_nodes(
    monkeypatch, capsys
):
    nodes = [f"tests/check.py::test_case[token={PRIVATE}{i}]" for i in (2, 1, 2)]
    nodes.append("tests/check.py::test_case")
    lines = [f"FAILED {node}" for node in nodes]
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(lines)))
    assert failures.main() == 1
    assert capsys.readouterr() == ("tests/[已隐藏]\ntests/check.py::test_case\n", "")
    outputs = []
    for entries in (lines, reversed(lines)):
        monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(entries)))
        assert failures.main(["--json"]) == 1
        result, out, err = read_json(capsys)
        assert not err and "tests/" not in out
        assert result["count"] == len(set(result["node_hashes"])) == 3
        outputs.append(out)
    assert outputs[0] == outputs[1]


def test_failure_empty_and_unreadable_stdin(monkeypatch, capsys):
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stream)
    assert failures.main(["--json"]) == 0
    assert read_json(capsys)[0] == {
        "status": "completed",
        "node_hashes": [],
        "count": 0,
    }
    stream.close()
    assert failures.main(["--json"]) == 2
    assert read_json(capsys)[0] == {"status": "error", "error": "input"}


@pytest.mark.parametrize(
    "line,cause",
    [
        (
            "::error::ADMISSION_REJECTED: skip baseline rejects the head",
            "skip_baseline",
        ),
        ("##[error]ADMISSION_ERROR: " + PRIVATE, "input"),
        ("ADMISSION_REJECTED: ", "unparsed"),
        ("ADMISSION_REJECT", "unparsed"),
        ("noise ADMISSION_REJECTED: signature", "unparsed"),
    ],
)
def test_admission_log_markers(line, cause):
    assert clusters.parse_log(line) == ({}, {cause})


@pytest.mark.parametrize(
    "code,status,cause",
    [(0, "accepted", None), (1, "rejected", "signature"), (2, "error", "input")],
)
def test_admission_json_matches_summary_and_exit_codes(
    monkeypatch, capsys, code, status, cause
):
    def precheck(*_):
        if code == 2:
            raise OSError(PRIVATE)
        return code == 0, "signature " + PRIVATE

    for key in ("GITHUB_ACTIONS", "GITHUB_STEP_SUMMARY", "GITHUB_OUTPUT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(admission, "precheck", precheck)
    args = ["--repo", "yueops", "--head", "a" * 40, "--base", "b" * 40]
    assert admission.main([*args, "--json"]) == code
    result, out, err = read_json(capsys)
    assert result["status"] == status
    assert result["causes"] == ([{"cause": cause, "count": 1}] if cause else [])
    assert result["risk"] == ("block" if code else "pass")
    if cause:
        assert result["diagnostics"][0]["code"] == cause
        assert result["diagnostics"][0]["hint"]
    else:
        assert result["diagnostics"] == []
    assert admission.main([*args, "--summary", "json"]) == code
    assert capsys.readouterr() == (out, err)


def test_admission_json_invalid_arguments_are_sanitized(capsys):
    assert admission.main(["--json", "--repo", PRIVATE]) == 2
    result, _, err = read_json(capsys)
    assert not err and result["status"] == "error"
