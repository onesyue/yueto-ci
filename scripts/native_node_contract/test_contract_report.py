"""Replay the real contract CLI against offline test fixtures or a local checkout.

    python scripts/native_node_contract/test_contract_report.py --kind yuelink --source PATH --json

The test harness observes the entry point's own checks in a fresh process.
Without --json, it runs the entry point unchanged.
"""

import hashlib
import importlib.util
import io
import json
import runpy
import shutil
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VALIDATOR = ROOT / "scripts/validate-native-node-contract.py"


def _replay_with_report() -> int:
    spec = importlib.util.spec_from_file_location("contract_under_test", VALIDATOR)
    assert spec and spec.loader
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)

    # Only instrument this instance of the script. Keep its dispatch, ordering,
    # fail-fast behavior and original error messages, including pre-check errors.
    checks = dict.fromkeys(("proto", "fragments", "trust"), "not_run")

    def observe(name, group):
        validate = getattr(cli, name)

        def record(*args, **kwargs):
            checks[group] = "failed"
            validate(*args, **kwargs)
            checks[group] = "passed"

        setattr(cli, name, record)

    observe("validate_canonical_proto_mirror", "proto")
    for product in ("node", "yueboard", "yuelink", "yueops"):
        observe(f"validate_{product}", "fragments")
    observe("validate_trust", "trust")

    output = io.StringIO()
    with redirect_stdout(output), redirect_stderr(output):
        try:
            code = cli.main()
        except SystemExit as exc:  # argparse help or usage error
            code = int(exc.code or 0)
        except (
            RuntimeError,
            OSError,
            ValueError,
            TypeError,
            LookupError,
            AttributeError,
        ) as exc:
            # Unhandled input errors also exit 1. Keep the failure and its type
            # in the report even when loading the policy fails before dispatch.
            code = 1
            print(f"{type(exc).__name__}: {exc}")
    report = {"checks": checks, "exit_code": code, "message": output.getvalue().strip()}
    print(json.dumps(report, sort_keys=True))
    return code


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
    assert json.loads(result.stdout) == {
        "checks": {"proto": proto, "fragments": fragments, "trust": trust},
        "exit_code": code,
        "message": (real.stderr or real.stdout).strip(),
    }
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
    failure = _assert_replay(args, 1, fragments="failed")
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
    _assert_replay(args, 1, proto="passed", fragments="failed")
    (board / relative).write_bytes(data + b"// changed\n")
    failure = _assert_replay(args, 1, proto="failed")
    assert "differs byte-for-byte" in failure


def test_usage_error_preserves_exit_code():
    _assert_replay(["--kind", "unknown"], 2)


def test_missing_policy_reports_failure_before_any_check(tmp_path, monkeypatch):
    # Isolate the policy root while importing the real package from this checkout.
    scripts = tmp_path / "scripts"
    replay = scripts / "native_node_contract" / Path(__file__).name
    replay.parent.mkdir(parents=True)
    shutil.copyfile(VALIDATOR, scripts / VALIDATOR.name)
    shutil.copyfile(__file__, replay)
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "scripts"))
    result = _run(replay, "--kind", "yuelink", "--source", tmp_path, "--json")
    assert result.returncode == 1 and not result.stderr
    report = json.loads(result.stdout)
    assert report["exit_code"] == 1
    assert report["checks"] == dict.fromkeys(("proto", "fragments", "trust"), "not_run")
    assert "native-node-contract.json" in report["message"]


if __name__ == "__main__":
    if "--json" in sys.argv[1:]:
        sys.argv.remove("--json")
        sys.argv[0] = str(VALIDATOR)
        raise SystemExit(_replay_with_report())
    runpy.run_path(str(VALIDATOR), run_name="__main__")
