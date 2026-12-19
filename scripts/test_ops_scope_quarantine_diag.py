"""服务范围、隔离项和验证计划的离线回归测试。"""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parent
SERVICES = ["checkin-api", "yue-bot", "yueops-web"]
PRIVATE = "private-input-do-not-log"


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


scope = load_script("ops-service-scope")
quarantine = load_script("ops_quarantine")
planner = load_script("plan-yueops-master-validate")


def run_script(script, *args, stdin=""):
    excluded = {"YUETO_CI_QUARANTINE", "YUETO_OPS_TEST_SOURCE", "GH_API_TOKEN", "GH_SOURCE_TOKEN"}
    env = {k: v for k, v in os.environ.items() if k not in excluded}
    return subprocess.run(
        [sys.executable, script.__file__, *args],
        input=stdin,
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )


def ops_plan():
    row = {"validation": "yueops", "repo": "onesyue/yueops", "ref": PRIVATE}
    return {
        "matrix": [dict(row, service=name) for name in reversed(SERVICES)],
        "validation_matrix": [row],
        "has_builds": True,
    }


def test_empty_diff_keeps_full_validation_and_distinguishes_missing_diff(tmp_path):
    paths = tmp_path / "diff"
    paths.write_text("")
    selection = tmp_path / "selection"
    args = ("filter-plan", "--dispatch", "all", "--paths", paths, "--selection-output", selection)
    plan = ops_plan()
    normal = run_script(scope, *args, stdin=json.dumps(plan))
    assert normal.returncode == 0 and not normal.stderr
    assert json.loads(normal.stdout)["validation_matrix"][0]["ops_services"] == SERVICES
    original_selection = selection.read_bytes()
    diag = run_script(scope, *args, "--json", stdin=json.dumps(plan))
    assert diag.returncode == 0 and not diag.stderr
    assert PRIVATE not in diag.stdout
    assert json.loads(diag.stdout) == {"empty_diff": True, "selected_services": SERVICES}
    assert selection.read_bytes() == original_selection

    plan["matrix"].reverse()
    paths.write_text(" \n\n")
    assert run_script(scope, "--json", *args, stdin=json.dumps(plan)).stdout == diag.stdout
    kept = run_script(
        scope, "filter-plan", "--dispatch", "all", "--keep-all", "--json", stdin=json.dumps(plan)
    )
    assert json.loads(kept.stdout)["empty_diff"] is None
    updated, _, stamped = scope.filter_plan(plan, None, "all")
    assert not stamped and updated == plan


def test_service_diagnostics_keep_verdict_and_hide_module_paths(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / f"test_bot_{PRIVATE}.py").touch()
    verdict = tmp_path / "yue-bot.json"
    for command in (
        ["owned-modules", "--source", tmp_path],
        ["write-verdict", "--outcome", "success", "--output", verdict],
        ["assert-promotable", "--verdicts", tmp_path],
    ):
        result = run_script(scope, *command, "--service", "yue-bot", "--json")
        assert result.returncode == 0 and not result.stderr
        assert PRIVATE not in result.stdout
        assert json.loads(result.stdout)["selected_services"] == ["yue-bot"]
    assert json.loads(verdict.read_text()) == {"service": "yue-bot", "status": "passed"}


def test_changed_paths_empty_git_diff(monkeypatch, capsys):
    monkeypatch.setattr(scope.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, b""))
    args = ["changed-paths", "--source", ".", "--base", "a" * 40]
    assert scope.main(args) == 0
    assert capsys.readouterr().out == ""
    assert scope.main([*args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"changed_path_count": 0, "empty_diff": True}


def test_unknown_dispatch_cannot_expand_to_every_service(tmp_path):
    with pytest.raises(scope.ScopeError):
        scope.filter_plan(ops_plan(), [], "missing-service")
    for dispatch in ("yue-node", "yue-node-validation"):
        empty = {"matrix": [], "validation_matrix": []}
        assert scope.filter_plan(empty, [], dispatch) == (empty, [], False)
    out = tmp_path / "selection"
    result = run_script(
        scope,
        "filter-plan",
        "--dispatch",
        PRIVATE,
        "--keep-all",
        "--json",
        "--selection-output",
        out,
        stdin=json.dumps(ops_plan()),
    )
    assert result.returncode == 1 and not result.stdout and not out.exists()
    assert PRIVATE not in result.stderr and json.loads(result.stderr)["error"]


@pytest.mark.parametrize("row", [None, {"service": "checkin-api", "validation": "yueops"}])
def test_malformed_matrix_is_a_scope_error(row):
    plan = ops_plan()
    plan["matrix"] = [row]
    result = run_script(
        scope, "filter-plan", "--dispatch", "all", "--keep-all", "--json", stdin=json.dumps(plan)
    )
    assert result.returncode == 1 and not result.stdout
    assert json.loads(result.stderr)["error"]


@pytest.mark.parametrize("script", [scope, quarantine, planner])
def test_invalid_arguments_are_not_echoed(script):
    result = run_script(script, "--json", f"--unknown={PRIVATE}")
    assert result.returncode == 2 and not result.stdout
    assert PRIVATE not in result.stderr and json.loads(result.stderr)["error"]


def test_unknown_shared_service_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("YUETO_OPS_TEST_SOURCE", str(tmp_path))
    monkeypatch.setenv("YUETO_SHARED_SELECTION", json.dumps([{"service": PRIVATE}]))
    monkeypatch.delenv("YUETO_CI_QUARANTINE", raising=False)
    with pytest.raises(ValueError, match="未知服务"):
        quarantine.pytest_configure(SimpleNamespace(rootpath=tmp_path))


def entry(nodeid):
    return {
        "nodeid": nodeid,
        "owner": PRIVATE,
        "reason": PRIVATE,
        "added": "2020-01-01",
        "expires": "2999-01-01",
    }


def write_cases(source, data):
    tests = source / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "quarantine.json").write_text(json.dumps(data))


@pytest.mark.parametrize(
    "data",
    [
        [],
        None,
        {"schema": 1, "entries": [None]},
        {"schema": 1, "entries": [entry("tests/test_a.py::")]},
        {"schema": 1, "entries": [entry("tests/../test_a.py::test_bad")]},
        {"schema": 1, "entries": [entry("tests/test_a.py::test_bad\n")]},
        {"schema": 1, "entries": [dict(entry("tests/test_a.py::test_bad"), expires="29990101")]},
    ],
)
def test_malformed_source_quarantine_fails_closed(tmp_path, data):
    write_cases(tmp_path, data)
    with pytest.raises(ValueError):
        quarantine.known_failures(tmp_path)


def test_quarantine_merges_sources_sorts_and_hides_parameters(tmp_path):
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        "schema: 1\nentries:\n  - id: tests/test_m.py::test_m\n"
        f"    owner: {PRIVATE}\n    expires: 2999-01-01\n    commit: {'f' * 40}\n"
        f"    failed: {quarantine.GITHUB_HTTPS_ORIGIN}/onesyue/yueops/actions/runs/1\n"
        f"    passed: {quarantine.GITHUB_HTTPS_ORIGIN}/onesyue/yueops/actions/runs/2\n"
    )
    entries = [entry(f"tests/test_z.py::test_z[{PRIVATE}]"), entry("tests/test_a.py::test_a")]
    write_cases(tmp_path, {"schema": 1, "entries": entries})
    args = ("--json", "--source", tmp_path, "--policy", policy)
    result = run_script(quarantine, *args)
    assert result.returncode == 0 and not result.stderr
    assert PRIVATE not in result.stdout and "https://" not in result.stdout
    assert json.loads(result.stdout)["quarantined_entries"] == [
        "tests/test_a.py::test_a",
        "tests/test_m.py::test_m",
        "tests/test_z.py::test_z[…]",
    ]
    write_cases(tmp_path, {"schema": 1, "entries": entries[::-1]})
    assert run_script(quarantine, *args).stdout == result.stdout
    write_cases(tmp_path, {"schema": 1, "entries": [entry(f"tests/test_bad.py::{PRIVATE}\n")]})
    bad = run_script(quarantine, *args)
    assert bad.returncode == 1 and not bad.stdout
    assert PRIVATE not in bad.stderr and json.loads(bad.stderr)["error"]


def test_validation_plan_default_and_diagnostic(monkeypatch, capsys):
    revisions = {"source": "a" * 40, "migration_base": "b" * 40, "board_revision": "c" * 40}
    monkeypatch.setattr(planner, "plan", lambda **kwargs: revisions)
    assert planner.main([]) == 0
    assert capsys.readouterr().out == json.dumps(revisions, sort_keys=True) + "\n"
    assert planner.main(["--json"]) == 0
    assert capsys.readouterr().out == json.dumps({"validation_plan": revisions}, sort_keys=True) + "\n"


@pytest.mark.parametrize("error", [planner.PlanError, ValueError])
def test_plan_failure_hides_sensitive_details(monkeypatch, capsys, error):
    def fail(**kwargs):
        raise error(PRIVATE)

    monkeypatch.setattr(planner, "plan", fail)
    assert planner.main(["--json"]) == 2
    captured = capsys.readouterr()
    assert not captured.out and PRIVATE not in captured.err and json.loads(captured.err)["error"]
