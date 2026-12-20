"""分片、受限重试和重扫计划的离线回归测试。"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from pytest_shards import reporting
from pytest_shards.sharding import assign_ordinary
from pytest_shards.timing import (
    load_weight_document,
    resolve_ordinary_weights,
    weights_from_events,
)

SCRIPTS = Path(__file__).resolve().parent
MODULES = [f"tests/test_{letter}.py" for letter in "abcdef"]


@pytest.mark.parametrize("weight", [None, 1])
def test_stable_stride_and_equal_weights(weight):
    weights = None if weight is None else dict.fromkeys(reversed(MODULES), weight)
    for count in range(1, len(MODULES) + 1):
        expected = [
            {"id": f"ordinary-{i:03d}", "modules": MODULES[i::count]}
            for i in range(count)
        ]
        assert assign_ordinary(MODULES[::-1], count, weights) == expected


def test_equal_load_prefers_the_shard_with_fewer_modules():
    weights = dict(zip(MODULES, [4, 3, 3, 1, 1, 1], strict=True))
    groups = assign_ordinary(MODULES, 2, weights)
    assert groups == assign_ordinary(MODULES[::-1], 2, weights)
    assert [len(group["modules"]) for group in groups] == [3, 3]
    assert [sum(weights[m] for m in group["modules"]) for group in groups] == [6, 7]
    assert sorted(m for group in groups for m in group["modules"]) == MODULES


@pytest.mark.parametrize("count", [0, -1, True, "2", 7])
def test_no_vacuous_or_empty_assignments(count):
    with pytest.raises(ValueError):
        assign_ordinary(MODULES, count, None)


def test_no_modules_or_duplicates():
    for modules in ([], MODULES * 2):
        with pytest.raises(ValueError):
            assign_ordinary(modules, 1, None)


def test_optional_timing_ignores_bad_rows_without_losing_valid_phases(tmp_path):
    events = tmp_path / "events.jsonl"
    assert load_weight_document(events) is None
    assert resolve_ordinary_weights(MODULES, None, tmp_path) is None

    def phase(module, seconds):
        return json.dumps(
            {
                "event": "phase_timing",
                "report_kind": "case",
                "duration_status": "measured",
                "nodeid": module + "::test_case",
                "duration_seconds": seconds,
            }
        )

    rows = [
        phase(MODULES[0], v) for v in ("0.2", None, False, -1, [], {}, float("inf"))
    ]
    events.write_text("\n".join(rows))
    assert resolve_ordinary_weights(MODULES, None, tmp_path) is None
    rows.extend(
        [
            phase(MODULES[0], 0.25),
            phase(MODULES[1], 0),
            phase(MODULES[2], 1e308),
            phase(MODULES[3], 10**400),
            "{bad json",
        ]
    )
    # 分次累加在 3.5 毫秒的取整边界会受输入顺序影响。
    rows.extend(phase(MODULES[4], v) for v in (0.0001, 0.0006, 0.0028))
    for ordered in (rows, rows[::-1]):
        events.write_text("\n".join(ordered))
        assert weights_from_events(events, MODULES) == {
            MODULES[0]: 250,
            MODULES[1]: 1,
            MODULES[4]: 4,
        }


@pytest.mark.parametrize("has_cases", [False, True])
def test_empty_shard_needs_a_nonempty_reference_union(tmp_path, monkeypatch, has_cases):
    groups = assign_ordinary(MODULES[:2], 2, None)
    plan = {
        "assignments": groups,
        "modules": MODULES[:2],
        "context": {"runner_image": "ci"},
        "source_revision": "a" * 40,
        "plan_sha256": "b" * 64,
    }
    monkeypatch.setattr(reporting, "validate_plan", lambda value: value)
    nodes = [MODULES[0] + "::test_case"] if has_cases else []
    (tmp_path / "joined.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "nodeids": nodes,
                "collection_skips": {},
                "invocation_id": "ref",
                "runner_context": plan["context"],
                "execution_context": {},
                "junit_sha256": "c" * 64,
            }
        )
    )
    directories = []
    for group in groups:
        directory = tmp_path / group["id"]
        directory.mkdir()
        (directory / "selection.json").write_text(
            json.dumps({"assignment_id": group["id"]})
        )
        directories.append(directory)

    def session(directory, value, assignment, *, expected_empty, execution_attempt):
        assert expected_empty == (not has_cases or assignment == groups[1])
        return {
            "assignment_id": directory.name,
            "invocation_id": directory.name,
            "runner_context": value["context"],
            "nodeids": [] if expected_empty else nodes,
            "pytest_process_exit_code": 5 if expected_empty else 0,
        }

    monkeypatch.setattr(reporting, "inspect_session", session)
    if not has_cases:
        with pytest.raises(ValueError):
            reporting.aggregate(plan, tmp_path, directories)
        return
    result = reporting.aggregate(plan, tmp_path, directories)
    assert result["case_count"] == 1
    assert result["shards"][1]["pytest_process_exit_code"] == 5


def run_cli(tmp_path, script, *args):
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
        env={
            "PATH": os.environ["PATH"],
            "PYTHONDONTWRITEBYTECODE": "1",
            "GITHUB_OUTPUT": str(tmp_path / "matrix"),
        },
    )


def test_shard_cli_rejects_invalid_count_and_missing_context(tmp_path):
    args = (
        SCRIPTS / "pytest-shards.py",
        "plan",
        "--source",
        ".",
        "--context",
        "absent",
        "--shards",
    )
    assert run_cli(tmp_path, *args, "bad").returncode == 2
    result = run_cli(tmp_path, *args, "1")
    assert result.returncode == 1 and not result.stdout
    assert json.loads(result.stderr)["status"] == "REJECTED"


@pytest.fixture
def planner(tmp_path):
    scripts = tmp_path / "scripts"
    (scripts / "lib").mkdir(parents=True)
    shutil.copy(SCRIPTS / "lib/ci_constants.py", scripts / "lib")
    return shutil.copy(SCRIPTS / "plan-rescan-targets.py", scripts)


@pytest.mark.parametrize(
    "failure",
    [
        "missing",
        "broken",
        "bad-service",
        "no-file",
        "bad-versions",
        "bad-tags",
        "output",
    ],
)
def test_rescan_input_or_output_failure_is_controlled(tmp_path, planner, failure):
    services = tmp_path / "services.json"
    output = tmp_path / "matrix"
    output.write_text("prior\n")
    if failure == "broken":
        services.write_text("{")
    elif failure == "bad-service":
        services.write_text('[{"service":"api","platforms":null}]')
    elif failure != "missing":
        services.write_text('[{"service":"api","platforms":"linux/amd64"}]')
    if failure == "bad-versions":
        (tmp_path / "api.json").write_text("[null]")
    if failure == "bad-tags":
        (tmp_path / "api.json").write_text('[{"metadata":{"container":"bad"}}]')
    if failure == "output":
        digest = "d" * 64
        tags = ["latest", f"promoted-{'a' * 40}-{digest}"]
        (tmp_path / "api.json").write_text(
            json.dumps(
                [
                    {
                        "name": "sha256:" + digest,
                        "metadata": {"container": {"tags": tags}},
                        "updated_at": "2026-01-01T00:00:00Z",
                    }
                ]
            )
        )
        output.unlink()
        output.mkdir()
    result = run_cli(tmp_path, planner, "--versions-dir", ".")
    assert result.returncode == 1 and not result.stdout
    assert result.stderr.startswith("::error::") and "Traceback" not in result.stderr
    if failure != "output":
        assert output.read_text() == "prior\n"


def test_rescan_requires_directory_argument(tmp_path, planner):
    assert run_cli(tmp_path, planner, "--versions-dir").returncode == 2


def shell(tmp_path, command, *args):
    body = (
        r"""
set -eu
source "$1"
shift
sleep() { echo "$1" >> waits; }
probe() {
    echo call >> calls
    if [[ $(wc -l < calls) -eq "$1" ]]; then
        echo complete
        return 0
    fi
    echo "$2"
    echo "$3" >&2
    return 37
}
curl() { return 98; }
"""
        + command
    )
    return subprocess.run(
        ["bash", "-c", body, "fixture", str(SCRIPTS / "ci-retry.sh"), *args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
        env={"PATH": os.environ["PATH"], "TMPDIR": str(tmp_path)},
    )


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("1", "0", "1"),
        ("0", "1", "1", "probe"),
        ("-1", "1", "1", "probe"),
        ("1+1", "1", "1", "probe"),
        ("100000000000000000000", "1", "1", "probe"),
        ("11", "0", "1", "probe"),
        ("2", "0", "1", ""),
        ("2", "-1", "1", "probe"),
        ("2", "0", "0", "probe"),
        ("2", "0", "x", "probe"),
    ],
)
def test_bad_retry_arguments_never_run_commands(tmp_path, args):
    result = shell(tmp_path, 'if ci_retry "$@"; then exit 0; else exit "$?"; fi', *args)
    assert result.returncode == 2
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [
        ("FAILED tests/test_api.py::test_case", "HTTP 503"),
        ("1 failed, 2 passed", "connection reset by peer"),
        ("=== 8 passed, 1 error in 2s ===", "HTTP 503"),
        ("", "FAILED (failures=1)\nHTTP 503"),
        ("", "AssertionError: HTTP 503"),
        ("", "HTTP 502\nERROR collecting tests/test_api.py"),
        ("no tests ran", "TLS handshake timeout"),
        ("", "HTTP 403\nHTTP 502"),
        ("", "HTTP 5000"),
        ("", "unknown failure"),
    ],
)
def test_real_failures_beat_transport_hints(tmp_path, stdout, stderr):
    result = shell(tmp_path, 'ci_retry 3 0 1 probe 2 "$@"', stdout, stderr)
    assert result.returncode == 37 and not result.stdout
    assert (tmp_path / "calls").read_text() == "call\n"
    assert not (tmp_path / "waits").exists()


@pytest.mark.parametrize(
    "message",
    [
        "Failed to connect to server: connection refused",
        "failed to do request: TLS handshake timeout",
        "HTTP 503 Error",
    ],
)
def test_transport_context_is_not_a_test_summary(tmp_path, message):
    result = shell(tmp_path, 'ci_retry 2 0 1 probe 2 partial "$1"', message)
    assert result.returncode == 0 and result.stdout == "complete\n"
    assert (tmp_path / "calls").read_text() == "call\ncall\n"


@pytest.mark.parametrize("code", [126, 127, 130])
def test_invocation_failure_or_interruption_is_terminal(tmp_path, code):
    result = shell(
        tmp_path,
        """
stop() { echo call >> calls; echo 'HTTP 503' >&2; return "$1"; }
ci_retry 2 0 1 stop "$1"
""",
        str(code),
    )
    assert result.returncode == code
    assert (tmp_path / "calls").read_text() == "call\n"
    assert not (tmp_path / "waits").exists()


@pytest.mark.parametrize("succeed_at", ["3", "4"])
def test_transport_retry_is_bounded_and_only_emits_success(tmp_path, succeed_at):
    result = shell(
        tmp_path, 'ci_retry 3 2 1 probe "$1" partial "HTTP/2 503"', succeed_at
    )
    assert result.returncode == (0 if succeed_at == "3" else 37)
    assert result.stdout == ("complete\n" if succeed_at == "3" else "")
    assert (tmp_path / "calls").read_text() == "call\n" * 3
    assert (tmp_path / "waits").read_text() == "2\n4\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["calls", "waits"]


def test_failed_second_attempt_returns_its_own_exit_code(tmp_path):
    result = shell(
        tmp_path,
        """
step() {
    if [[ -f calls ]]; then echo 'AssertionError: HTTP 503' >&2; return 17; fi
    probe 9 partial 'connection reset by peer'
}
ci_retry 3 0 1 step
""",
    )
    assert result.returncode == 17 and not result.stdout
    assert (tmp_path / "waits").read_text() == "0\n"


def test_missing_error_file_is_not_retryable(tmp_path):
    result = shell(tmp_path, "ci_retryable_stderr absent")
    assert result.returncode == 1


@pytest.mark.parametrize("fail_at", ["metadata", "headers"])
def test_release_api_propagates_download_failure_in_conditional(tmp_path, fail_at):
    result = shell(
        tmp_path,
        r"""
fail_at=$1
ci_download() {
    echo call >> calls
    if [[ -f meta ]]; then return 36; fi
    if [[ "$fail_at" == metadata ]]; then return 35; fi
    touch meta
    echo '{"assets":[{"name":"tool","url":"https://api.github.com/assets/tool"}]}'
}
if ci_release_asset_api 2 tool https://github.com/org/repo/releases/download/v1/tool; then
    exit 0
else
    exit "$?"
fi
""",
        fail_at,
    )
    assert result.returncode == (35 if fail_at == "metadata" else 36)
    assert (tmp_path / "calls").read_text() == "call\n" * (
        1 if fail_at == "metadata" else 2
    )
