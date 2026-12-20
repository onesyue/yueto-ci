"""Replay the real contract CLI against offline test fixtures or a local checkout.

    python scripts/native_node_contract/test_contract_report.py --kind yuelink --source PATH --json

JSON mode runs the entry point's independent checks in a fresh process and
reports all failed components. Without --json the entry point runs unchanged.
"""

import hashlib
import json
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VALIDATOR = ROOT / "scripts/validate-native-node-contract.py"


def _run(script, *args):
    return subprocess.run(
        [sys.executable, str(script), *args],
        text=True,
        capture_output=True,
        check=False,
    )


def _assert_replay(
    args, code, *, proto="not_run", fragments="not_run", trust="not_run"
):
    real = _run(VALIDATOR, *args)
    assert real.returncode == code, real.stderr
    plain = _run(__file__, *args)
    assert (plain.returncode, plain.stdout, plain.stderr) == (
        code,
        real.stdout,
        real.stderr,
    )
    result = _run(__file__, "--json", *args)
    assert result.returncode == code, result.stderr
    assert result.stderr == ""
    report = json.loads(result.stdout)
    assert report["checks"] == {"proto": proto, "fragments": fragments, "trust": trust}
    assert report["exit_code"] == code
    assert report["message"] == (real.stderr or real.stdout).strip()
    failed = {name for name, status in report["checks"].items() if status == "failed"}
    assert set(report["mismatches"]) == ({"usage"} if code == 2 else failed)
    return result.stdout


def test_report_observes_fragment_and_trust_failures(tmp_path, monkeypatch):
    # Reuse the product fixtures without running any live-checkout tests.
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    link = runpy.run_path(str(ROOT / "tests/test_yuelink_native_contract.py"))
    trust = runpy.run_path(str(ROOT / "tests/test_ytc_trust_contract_20261210.py"))
    link["_seed_yuelink_fixture"](tmp_path)
    trust["_write"](tmp_path, trust["yuelink_files"]())
    args = ["--kind", "yuelink", "--source", tmp_path]
    _assert_replay(args, 0, fragments="passed", trust="passed")

    (tmp_path / "lib/shared/trust_roots.dart").unlink()
    failure = _assert_replay(args, 1, fragments="passed", trust="failed")
    assert "trust_roots.dart" in failure
    assert _run(__file__, *args, "--json").stdout == failure

    summary = tmp_path / "lib/domain/account/device_summary.dart"
    summary.write_text("final floor = ;", encoding="utf-8")
    failure = _assert_replay(args, 1, fragments="failed", trust="failed")
    assert "missing native contract fragments" in failure

    summary.write_bytes(b"\xff")
    result = _run(__file__, "--json", *args)
    assert result.returncode == 1 and not result.stderr
    report = json.loads(result.stdout)
    assert report["checks"]["fragments"] == "failed"
    assert "UnicodeDecodeError" in report["message"]


def test_report_distinguishes_proto_failure_from_later_checks(tmp_path):
    node, board = tmp_path / "node", tmp_path / "board"
    relative = Path("proto/yuenode/v1/yuenode.proto")
    data = b'syntax = "proto3";\n'
    for root in (node, board):
        (root / relative).parent.mkdir(parents=True)
        (root / relative).write_bytes(data)
    (node / "proto/CANONICAL.sha256").write_text(
        f"{hashlib.sha256(data).hexdigest()}  yuenode/v1/yuenode.proto\n",
        encoding="utf-8",
    )
    args = ["--kind", "yue-node", "--source", node, "--yueboard-contract-source", board]
    _assert_replay(args, 1, proto="passed", fragments="failed", trust="failed")
    (board / relative).write_bytes(data + b"// changed\n")
    failure = _assert_replay(args, 1, proto="failed", fragments="failed", trust="failed")
    assert "differs byte-for-byte" in failure


def test_usage_error_preserves_exit_code():
    _assert_replay(["--kind", "unknown"], 2)


def test_invalid_policy_reports_failure_before_any_check(tmp_path, monkeypatch):
    # Isolate the policy root while importing the real package from this checkout.
    scripts = tmp_path / "scripts"
    replay = scripts / "native_node_contract" / Path(__file__).name
    replay.parent.mkdir(parents=True)
    shutil.copyfile(VALIDATOR, scripts / VALIDATOR.name)
    shutil.copyfile(__file__, replay)
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "scripts"))
    policy = tmp_path / "native-node-contract.json"
    for content, error in (
        (None, policy.name),
        ("{", "JSONDecodeError"),
        ("[]", "integer version"),
        ("{}", "integer version"),
        ('{"version": true}', "integer version"),
        ('{"version": 9, "version": 9}', "duplicate key 'version'"),
        ('{"version": 9, "layout": {"a": {}, "a": {}}}', "duplicate key 'a'"),
    ):
        if content is not None:
            policy.write_text(content, encoding="utf-8")
        result = _run(replay, "--kind", "yuelink", "--source", tmp_path, "--json")
        assert result.returncode == 1 and not result.stderr
        report = json.loads(result.stdout)
        assert report["exit_code"] == 1
        assert report["checks"] == dict.fromkeys(("proto", "fragments", "trust"), "not_run")
        assert error in report["mismatches"]["input"]["message"]


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "scripts"))
    from native_node_contract.__main__ import main

    raise SystemExit(main(VALIDATOR))
