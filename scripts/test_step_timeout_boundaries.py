"""Offline CLI checks for the workflow timeout policy and its JSON report."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

CHECKER = Path(__file__).with_name("check_step_timeouts.py")
VARIABLE = "TEST_STEP_TIMEOUT_MINUTES"
REFERENCE = "${{ fromJSON(env.TEST_STEP_TIMEOUT_MINUTES) }}"


def run_checker(path, *args):
    return subprocess.run(
        [sys.executable, CHECKER, path, *args],
        text=True,
        capture_output=True,
        check=False,
    )


def workflow(value, **job):
    step = {"name": "Test", "run": "pytest -q", "timeout-minutes": REFERENCE}
    return {"env": {VARIABLE: value}, "jobs": {"ci": {"steps": [step], **job}}}


def summary(path, *, ok):
    result = run_checker(path, "--json")
    assert result.returncode == int(not ok)
    assert result.stderr == ""
    data = json.loads(result.stdout)
    assert data["ok"] is ok
    assert bool(data["errors"]) is not ok
    return data


@pytest.mark.parametrize("value", [1, "1", 360, "360"])
def test_timeout_inclusive_step_limits_and_quiet_default(tmp_path, value):
    path = tmp_path / "build.yml"
    path.write_text(json.dumps(workflow(value)))
    default = run_checker(path)
    assert default.returncode == 0 and default.stdout == default.stderr == ""
    assert summary(path, ok=True) == {"ok": True, "checked": 1, "errors": []}


@pytest.mark.parametrize(
    "raw",
    [
        "0",
        "-1",
        "361",
        '"361"',
        "true",
        "null",
        "1.5",
        "1.0",
        "01",
        "+1",
        '" 1"',
        '"1 "',
        '"1e2"',
        "[]",
        "9" * 5000,
    ],
    ids=lambda raw: raw if len(raw) < 30 else "oversized",
)
def test_timeout_rejects_noncanonical_or_out_of_range_minutes(tmp_path, raw):
    path = tmp_path / "build.yml"
    path.write_text(
        f"env:\n  {VARIABLE}: {raw}\n"
        "jobs:\n  ci:\n    steps:\n      - run: go test ./...\n"
        f"        timeout-minutes: {REFERENCE}\n"
    )
    data = summary(path, ok=False)
    assert data["checked"] == 1
    assert VARIABLE in data["errors"][0]
    assert "go test" not in data["errors"][0]


@pytest.mark.parametrize(("minutes", "ok"), [(9, True), (10, False), (11, False)])
def test_timeout_must_expire_before_explicit_job_budget(tmp_path, minutes, ok):
    path = tmp_path / "build.yml"
    path.write_text(json.dumps(workflow(minutes, **{"timeout-minutes": 10})))
    data = summary(path, ok=ok)
    default = run_checker(path)
    assert default.returncode == int(not ok)
    assert default.stdout == ""
    assert default.stderr.splitlines() == data["errors"]


@pytest.mark.parametrize("scope", ["job", "step"])
def test_timeout_override_cannot_exceed_limit(tmp_path, scope):
    path = tmp_path / "build.yml"
    document = workflow("5")
    job = document["jobs"]["ci"]
    owner = job if scope == "job" else job["steps"][0]
    owner["env"] = {VARIABLE: "361"}
    path.write_text(json.dumps(document))
    assert f"{scope} env" in summary(path, ok=False)["errors"][0]


def test_timeout_compares_the_effective_override_with_the_job_budget(tmp_path):
    path = tmp_path / "build.yml"
    document = workflow("25", **{"timeout-minutes": 10, "env": {VARIABLE: "5"}})
    path.write_text(json.dumps(document))
    assert summary(path, ok=True)["checked"] == 1
    document["jobs"]["ci"]["steps"][0]["env"] = {VARIABLE: "10"}
    path.write_text(json.dumps(document))
    assert "below job" in summary(path, ok=False)["errors"][0]


@pytest.mark.parametrize(
    "raw", ["jobs: [", "{}", "jobs: {ci: {steps: [null]}}", "jobs: {}"]
)
def test_timeout_invalid_workflow_reports_json_without_traceback(tmp_path, raw):
    path = tmp_path / "build.yml"
    path.write_text(raw)
    assert summary(path, ok=False)["checked"] == 0


@pytest.mark.parametrize(
    "raw",
    [
        b"\xff",
        b'jobs: {ci: {steps: [{run: "\\UFFFFFFFF"}]}}',
        b"jobs: {ci: {steps: [{run: pytest, run: echo}]}}",
        b"jobs: {ci: {}, ci: {steps: [{run: pytest}]}}",
    ],
)
def test_malformed_yaml_cannot_overwrite_a_check(tmp_path, raw):
    path = tmp_path / "build.yml"
    path.write_bytes(raw)
    data = summary(path, ok=False)
    assert data["checked"] == 0
    assert data["errors"] in (["cannot read workflow"], ["invalid workflow YAML"])
    default = run_checker(path)
    assert (default.returncode, default.stdout) == (1, "")
    assert default.stderr.splitlines() == data["errors"]


@pytest.mark.parametrize(
    "job",
    [
        {},
        {"steps": []},
        {"uses": "./.github/workflows/shared.yml", "steps": [{"run": "echo done"}]},
        {"steps": [{"name": "private-fixture"}]},
        {"steps": [{"run": " "}]},
        {"steps": [{"uses": "action", "run": "echo private-fixture"}]},
        {"steps": [{"name": ["private-fixture"], "run": "pytest"}]},
    ],
)
def test_invalid_job_beside_a_bounded_step_fails(tmp_path, job):
    path = tmp_path / "build.yml"
    document = workflow(10)
    document["jobs"]["broken"] = job
    path.write_text(json.dumps(document))
    data = summary(path, ok=False)
    assert data["checked"] == 1
    assert "broken" in data["errors"][0]
    assert "private-fixture" not in str(data)


def test_reusable_workflow_and_unnamed_step_diagnostics(tmp_path):
    path = tmp_path / "build.yml"
    document = workflow(10)
    document["jobs"]["shared"] = {"uses": "./.github/workflows/shared.yml"}
    path.write_text(json.dumps(document))
    assert summary(path, ok=True)["checked"] == 1
    document["jobs"]["ci"]["steps"].append({"run": "pytest private-fixture"})
    path.write_text(json.dumps(document))
    data = summary(path, ok=False)
    assert "ci / step 2" in data["errors"][0]
    assert "private-fixture" not in str(data) + run_checker(path).stderr
    usage = run_checker(path, "--json", "--bad=private-fixture")
    assert usage.returncode == 2 and usage.stderr == ""
    assert "private-fixture" not in usage.stdout
    assert not json.loads(usage.stdout)["ok"]


def test_sensitive_labels_use_job_and_step_numbers(tmp_path):
    path = tmp_path / "build.yml"
    steps = [{"name": "Bearer private-fixture", "run": "pytest"}]
    path.write_text(json.dumps({"jobs": {"secret-private-fixture": {"steps": steps}}}))
    data = summary(path, ok=False)
    assert data["errors"][0].startswith("job 1 / step 1:")
    assert run_checker(path).stderr.splitlines() == data["errors"]


def test_timeout_missing_and_literal_references_report_all_build_steps(tmp_path):
    path = tmp_path / "build.yml"
    steps = [
        {"name": "Test", "run": "pytest"},
        {"id": "build", "uses": "docker/build-push-action@v6", "timeout-minutes": 2},
        {"run": "echo done"},
    ]
    path.write_text(json.dumps(workflow("5", steps=steps)))
    data = summary(path, ok=False)
    assert data["checked"] == 2
    assert [error.split(":")[0] for error in data["errors"]] == [
        "ci / Test",
        "ci / build",
    ]
