"""三个命令的离线输入、输出与只读边界。"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent
BOARD = "board-validation-output.py"
FAILURES = "ci_check_failures.py"
PREPARED = "ci_check_prepared.py"
PRIVATE = "private-fixture-value"


def invoke(script, *args, data=b"", **env):
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script), *args],
        input=data, capture_output=True, timeout=10, check=False,
        env={**os.environ, "PYTHONIOENCODING": "utf-8:strict", **env},
    )


def diagnostic(script, *args, code=0, **kwargs):
    result = invoke(script, "--json", *args, **kwargs)
    assert result.returncode == code
    assert result.stderr == b""
    assert PRIVATE.encode() not in result.stdout
    assert len(result.stdout.splitlines()) == 1
    value = json.loads(result.stdout)
    assert value["exit_code"] == code
    return value


@pytest.mark.parametrize("script", [BOARD, FAILURES, PREPARED])
def test_invalid_arguments_do_not_echo_input(script):
    assert diagnostic(script, "--" + PRIVATE, code=2)["error"] == "参数无效"


@pytest.mark.parametrize("data", [b"", b"\t\t\n", b"job\t\tFAILED tests/\nERROR "])
def test_empty_steps_and_missing_node_ids(data):
    assert diagnostic(FAILURES, data=data)["failure_count"] == 0
    plain = invoke(FAILURES, data=data)
    assert (plain.returncode, plain.stdout, plain.stderr) == (0, b"", b"")


def test_truncated_log_keeps_complete_nodes_and_replaces_bad_bytes():
    data = (
        b"job\t\t2026-12-19T00:00:00Z FAILED tests/a.py::case[x - y] - \xff\n"
        b"ERROR tests/b.py::\nFAILED tests/b.py::case[unfin\n"
        b"FAILED tests/a.py::case[x - y]\n"
        b"ERROR tests/c.py::case -"
    )
    plain = invoke(FAILURES, data=data)
    assert plain.returncode == 1 and plain.stderr == b""
    assert plain.stdout == b"tests/a.py::case[x - y]\ntests/c.py::case\n"
    assert diagnostic(FAILURES, data=data, code=1) == {
        "exit_code": 1, "failure_count": 2, "invalid_utf8": True, "line_count": 5,
    }


def test_step_name_is_not_a_failure_and_timestamp_like_parameters_survive():
    data = (
        b"job\tFAILED tests/fake.py::case - step\t2026-12-19T00:00:00Z PASSED tests/a.py\n"
        b"job\t\t2026-12-19T00:00:01.001Z FAILED tests/a b/c.py::case[Z x] - error"
    )
    plain = invoke(FAILURES, data=data)
    assert plain.returncode == 1
    assert plain.stdout == b"tests/a b/c.py::case[Z x]\n"


def test_failure_summary_is_stable_and_excludes_parameters_and_messages():
    data = f"FAILED tests/a.py::case[{PRIVATE}] - token={PRIVATE}".encode()
    first = invoke(FAILURES, "--json", data=data)
    second = invoke(FAILURES, "--json", data=data)
    assert first.stdout == second.stdout
    assert diagnostic(FAILURES, data=data, code=1) == {
        "exit_code": 1, "failure_count": 1, "invalid_utf8": False, "line_count": 1,
    }


def test_board_preview_never_executes_or_appends(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "board-validation.sh").write_text('touch "$2/ran"\nexit 17\n')
    output = tmp_path / "output"
    output.write_text(PRIVATE)
    args = ("frontends", tmp_path, tmp_path, tmp_path, "--frontend-phase", "prepare")
    result = diagnostic(BOARD, *args, GITHUB_OUTPUT=str(output))
    assert result == {
        "role": "frontends", "phase": "prepare", "expected_output": "layout",
        "result": "未检查", "exit_code": 0,
    }
    assert not (tmp_path / "ran").exists()
    assert output.read_text() == PRIVATE


def test_board_rejects_unknown_role_phase_pair():
    assert diagnostic(BOARD, "components", "--frontend-phase", "lint", code=2)["error"]


@pytest.mark.parametrize(("data", "status", "code", "state"), [
    (b"visual=compared\n", 0, 0, "有效"),
    (b"visual=compared", 0, 2, "无效"),
    (b"visual=\xff\n", 17, 17, "无效"),
    (None, 0, 2, "无效"),
    (None, 17, 17, "无输出"),
])
def test_board_inspects_existing_result_without_export(tmp_path, data, status, code, state):
    path = tmp_path / PRIVATE
    if data is not None:
        path.write_bytes(data)
    output = tmp_path / "output"
    value = diagnostic(
        BOARD, "e2e", "--frontend-phase", "test", "--result", path,
        "--status", str(status), code=code, GITHUB_OUTPUT=str(output),
        PYTHONIOENCODING="ascii:strict",
    )
    assert value["result"] == state and value["expected_output"] == "visual"
    assert not output.exists()


def test_board_rejects_symlink_and_allows_phase_without_output(tmp_path):
    path = tmp_path / "result"
    args = ("frontends", "--frontend-phase", "lint", "--result", path)
    value = diagnostic(BOARD, *args)
    assert value["expected_output"] is None and value["result"] == "无输出"
    path.symlink_to(tmp_path / PRIVATE)
    assert diagnostic(BOARD, *args, code=2)["result"] == "无效"


@pytest.fixture
def prepared(tmp_path):
    checkouts = tmp_path / "checkouts.abc"
    names = ("source", "board", "policy")
    for name in names:
        (checkouts / name / ".git").mkdir(parents=True)
    receipt = tmp_path / (PRIVATE + ".json")
    identities = dict.fromkeys((*names, "base"), "a" * 40)
    value = {
        "schema": 1, "identities": identities, "checkouts": str(checkouts.resolve()),
        "default_branches": dict.fromkeys(names, "b" * 40),
    }
    args = ["--receipt", receipt]
    for name, sha in identities.items():
        args.extend(["--" + name, sha])
    return checkouts, receipt, value, args


def test_prepared_preview_never_writes_or_consumes(prepared):
    checkouts, receipt, value, args = prepared
    marker = checkouts / ".ci-check-owned.json"
    script = receipt.parent / PREPARED
    shutil.copyfile(SCRIPTS / PREPARED, script)
    lib = receipt.parent / "lib"
    lib.mkdir()
    shutil.copyfile(SCRIPTS / "lib/ci_constants.py", lib / "ci_constants.py")
    before = diagnostic(script, "prepare", "--directory", checkouts, *args,
                        PATH="", PYTHONDONTWRITEBYTECODE="")
    assert before == {"operation": "prepare", "git_checked": False, "exit_code": 0}
    assert not receipt.exists() and not marker.exists()
    assert not (lib / "__pycache__").exists()
    receipt.write_text(json.dumps(value))
    marker.write_text(receipt.read_text())
    claim = ("claim", "--directory", receipt.parent, *args)
    after = diagnostic(PREPARED, *claim, PATH="")
    assert after == {"operation": "claim", "git_checked": False, "exit_code": 0}
    assert not (checkouts / ".claimed").exists()
    (checkouts / ".claimed").touch()
    assert diagnostic(PREPARED, *claim, code=2, PYTHONIOENCODING="ascii:strict")["error"]


@pytest.mark.parametrize("field", ["checkouts", "default_branches", "marker"])
def test_prepared_rejects_wrong_types_and_mismatched_ownership(prepared, field):
    checkouts, receipt, value, args = prepared
    if field != "marker":
        value[field] = None
    receipt.write_text(json.dumps(value))
    marker = checkouts / ".ci-check-owned.json"
    if field == "marker":
        value["extra"] = PRIVATE
    marker.write_text(json.dumps(value))
    claim = ("claim", "--directory", receipt.parent, *args)
    assert diagnostic(PREPARED, *claim, code=2)["error"]
    assert not (checkouts / ".claimed").exists()
    if field != "marker":
        plain = invoke(PREPARED, *claim, PATH="")
        assert plain.returncode == 2 and b"Traceback" not in plain.stderr


@pytest.mark.parametrize("broken", [
    b"[]", b"null", b'{"schema":', b"\xff", "schema", "checkouts", "default_branches", "identities",
])
def test_bad_receipts_are_rejected_without_traceback(prepared, broken):
    checkouts, receipt, value, args = prepared
    if isinstance(broken, str):
        del value[broken]
        broken = json.dumps(value).encode()
    receipt.write_bytes(broken)
    claim = ("claim", "--directory", receipt.parent, *args)
    assert diagnostic(PREPARED, *claim, code=2)["error"]
    plain = invoke(PREPARED, *claim)
    assert plain.returncode == 2 and not plain.stdout and b"Traceback" not in plain.stderr
    assert not (checkouts / ".claimed").exists()
