"""Offline CLI contracts for the three read-only CI diagnostics."""

import hashlib
import importlib.util
import json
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
finder = load_script("find-dispatched-workflow-run")
manifest = load_script("check_flag_manifest")
PRIVATE = "private-fixture-value"
TITLE = "yueops " + "a" * 40 + " " + PRIVATE
RUN = {"databaseId": 7, "displayTitle": TITLE}
RUNS_JSON = json.dumps([RUN])
JOB = {
    "id": 42,
    "name": PRIVATE,
    "conclusion": "failure",
    "steps": [{"name": clusters.PYTEST_STEPS[0], "conclusion": "failure"}],
}


def diagnostic(capsys, main, *, code=0, args=(), **kwargs):
    assert main(["--json", *args], **kwargs) == code
    out, err = capsys.readouterr()
    assert err == ""
    assert PRIVATE not in out
    result = json.loads(out)
    assert result["ok"] is (code == 0)
    assert out == json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n"
    return result


def fake_gh(*, runs=RUNS_JSON, jobs=None, log="", success="[]"):
    def gh(args):
        if args[:2] == ["run", "list"]:
            return success if "success" in args else runs
        if args[0] == "api":
            assert args == ["api", "repos/onesyue/yueto-ci/actions/runs/7/jobs?per_page=100"]
            return jobs if jobs is not None else json.dumps({"jobs": [JOB]})
        assert args == ["run", "view", "--repo", "onesyue/yueto-ci", "--job", "42", "--log-failed"]
        if isinstance(log, Exception):
            raise log
        return log

    return gh


def test_clusters_group_shards_and_never_echo_log_fields(capsys):
    node = f"tests/test_ci.py::test_key[{PRIVATE}]"
    gh = fake_gh(
        jobs=json.dumps([JOB, JOB]),
        log=f"FAILED {node} - {PRIVATE}\n",
        success=json.dumps([{"displayTitle": TITLE}]),
    )
    result = diagnostic(capsys, clusters.main, gh=gh)
    assert result == diagnostic(capsys, clusters.main, gh=gh)
    assert result["stats"] == {"runs": 1, "pytest_jobs": 2, "jobs_without_node_ids": 0, "log_errors": 0}
    assert result["clusters"] == [
        {
            "node_hash": hashlib.sha256(node.encode()).hexdigest(),
            "classification": "flake",
            "count": 1,
            "runs": [7],
        }
    ]


def test_cluster_default_text_and_limits(capsys):
    gh = fake_gh(log="FAILED tests/test_ci.py::test_a - assert False")
    assert clusters.main([], gh=gh) == 0
    expected = (
        "runs 1\npytest_jobs 1\njobs_without_node_ids 0\nlog_errors 0\n"
        "1\treal\ttests/test_ci.py::test_a\tassert False\n"
    )
    assert capsys.readouterr() == (expected, "")
    assert clusters.main(["--limit", "0"], gh=gh) == 2
    assert capsys.readouterr() == ("", "limit must be 1..50\n")


@pytest.mark.parametrize("args", [("--limit", "51"), ("--limit", PRIVATE), ("--" + PRIVATE,)])
def test_invalid_cluster_options_do_not_echo_arguments(capsys, args):
    diagnostic(capsys, clusters.main, args=args, code=2, gh=lambda _: pytest.fail())


@pytest.mark.parametrize(
    "kwargs, counts",
    [
        ({"runs": "[]"}, (0, 0, 0, 0)),
        ({"jobs": '{"jobs":[]}'}, (1, 0, 0, 0)),
        ({"log": ""}, (1, 1, 1, 0)),
        ({"log": RuntimeError(PRIVATE)}, (1, 1, 0, 1)),
    ],
)
def test_empty_results_and_unavailable_logs(capsys, kwargs, counts):
    result = diagnostic(capsys, clusters.main, gh=fake_gh(**kwargs))
    assert result["clusters"] == []
    keys = ("runs", "pytest_jobs", "jobs_without_node_ids", "log_errors")
    assert result["stats"] == dict(zip(keys, counts))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"runs": ""},
        {"runs": PRIVATE},
        {"runs": "{}"},
        {"runs": "[null]"},
        {"runs": "[{}]"},
        {"runs": json.dumps([{**RUN, "databaseId": True}])},
        {"jobs": "{}"},
        {"jobs": '{"jobs":null}'},
        {"jobs": "[1]"},
        {"jobs": "[{}]"},
        {"jobs": json.dumps([{**JOB, "steps": [None]}])},
        {"jobs": json.dumps([{**JOB, "id": PRIVATE}])},
        {"success": "null"},
        {"success": "[{}]"},
        {"success": '[{"displayTitle":{}}]'},
    ],
)
def test_bad_api_responses_are_not_clean_runs(capsys, kwargs):
    assert diagnostic(capsys, clusters.main, code=1, gh=fake_gh(**kwargs))["error"]


def test_gh_failure_is_sanitized(capsys):
    def unavailable(_):
        raise RuntimeError(f"Authorization: Bearer {PRIVATE}")

    diagnostic(capsys, clusters.main, code=1, gh=unavailable)


@pytest.fixture
def runs(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("TITLE", TITLE)
    (tmp_path / "before-runs.json").write_text("[]")
    (tmp_path / "after-runs.json").write_text(RUNS_JSON)
    return tmp_path


@pytest.mark.parametrize(
    "before, after, expected",
    [
        ([], [], None),
        ([], [RUN], 7),
        ([RUN], [RUN], None),
        ([], [RUN, {**RUN, "databaseId": 8}], None),
        ([RUN], [RUN, {**RUN, "databaseId": 8}], 8),
    ],
)
def test_dispatch_preserves_retry_and_numeric_output(capsys, runs, before, after, expected):
    (runs / "before-runs.json").write_text(json.dumps(before))
    (runs / "after-runs.json").write_text(json.dumps(after))
    assert finder.main([]) == 0
    assert capsys.readouterr() == ("" if expected is None else f"{expected}\n", "")
    assert diagnostic(capsys, finder.main) == {
        "ok": True,
        "run_id": expected,
        "before_count": len(before),
        "after_count": len(after),
    }


@pytest.mark.parametrize(
    "data",
    [
        "",
        PRIVATE,
        "{}",
        "[null]",
        "[{}]",
        json.dumps([{**RUN, "databaseId": True}]),
        json.dumps([{**RUN, "databaseId": 0}]),
        json.dumps([{**RUN, "displayTitle": []}]),
    ],
)
def test_dispatch_rejects_malformed_lists(capsys, runs, data):
    (runs / "before-runs.json").write_text(data)
    diagnostic(capsys, finder.main, code=2)
    assert finder.main([]) == 2
    out, err = capsys.readouterr()
    assert not out and err and PRIVATE not in err


@pytest.mark.parametrize("row", [{}, {"displayTitle": TITLE}, {**RUN, "databaseId": []}])
def test_dispatch_cannot_match_an_incomplete_snapshot(row):
    assert finder.find_run(TITLE, [row], [RUN]) is None
    assert finder.find_run(TITLE, [], [row]) is None


def test_dispatch_requires_explicit_directory_and_title(capsys, runs, monkeypatch):
    monkeypatch.chdir(runs)
    monkeypatch.delenv("RUNNER_TEMP")
    diagnostic(capsys, finder.main, code=2)
    monkeypatch.setenv("RUNNER_TEMP", str(runs))
    monkeypatch.setenv("TITLE", "  ")
    diagnostic(capsys, finder.main, code=2)


FLAG = {"name": "ENABLE_TEST", "kind": "switch", "default": "", "scripts": ["test.sh"]}


@pytest.fixture
def policy(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "ROOT", tmp_path)
    (tmp_path / "policy").mkdir()
    (tmp_path / "scripts").mkdir()
    return tmp_path / "policy/flags.json"


def test_manifest_empty_default_and_drift(capsys, policy):
    policy.write_text(json.dumps({"flags": [FLAG]}))
    script = manifest.ROOT / "scripts/test.sh"
    script.write_text('echo "${ENABLE_TEST:-}"')
    assert manifest.main([]) == 0
    assert capsys.readouterr() == ("CI flag manifest matches workflow and script defaults\n", "")
    assert diagnostic(capsys, manifest.main) == {"ok": True, "error_count": 0}
    policy.write_text(json.dumps({"flags": [{**FLAG, "name": PRIVATE, "default": PRIVATE}]}))
    assert diagnostic(capsys, manifest.main, code=1)["error_count"] == 1


@pytest.mark.parametrize("field", ["name", "kind", "default", "scripts"])
def test_manifest_missing_field(capsys, policy, field):
    flag = {**FLAG, "name": PRIVATE}
    del flag[field]
    policy.write_text(json.dumps({"flags": [flag]}))
    result = diagnostic(capsys, manifest.main, code=1)
    assert "第 1 项" in result["error"]
    assert manifest.main([]) == 1
    assert capsys.readouterr() == ("", result["error"] + "\n")


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"flags": []},
        {"flags": [None]},
        {"flags": [{**FLAG, "input": []}]},
        {"flags": [{**FLAG, "scripts": PRIVATE}]},
        {"flags": [{**FLAG, "scripts": [""]}]},
    ],
)
def test_invalid_manifest_shape(capsys, policy, payload):
    policy.write_text(json.dumps(payload))
    assert diagnostic(capsys, manifest.main, code=1)["error_count"] == 1
