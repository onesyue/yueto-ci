"""用 python3 tests/test_lens_report.py --diagnostic-summary 离线检查受校验的记录插件。"""
import importlib.util
import json
import math
import sys
from pathlib import Path

import pytest

RECORDER = Path(__file__).resolve().parents[1] / "scripts/lens_report.py"
PHASES = ("setup", "call", "teardown")


def sample_lines(exitstatus=0):
    """Run the real hooks with an isolated in-memory sink and fixed clocks."""
    spec = importlib.util.spec_from_file_location("sample_lens", RECORDER)
    assert spec and spec.loader
    lens = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lens)
    rows = [{"event": "start"}]
    vars(lens).update(_active=True, _write=rows.append, _session_id="sample",
                      _monotonic=lambda: 1.0, _time_ns=lambda: 1_000_000_000)
    for when, duration in zip(PHASES, (0.125, 0.5, 0.125)):
        report = pytest.TestReport(nodeid="sample.py::test_case", location=("sample.py", 1, "test_case"),
                                   keywords={}, outcome="failed" if exitstatus == 1 and when == "call" else "passed",
                                   longrepr=None, when=when, duration=duration)
        lens.pytest_runtest_logreport(report)
    lens.pytest_sessionfinish(None, exitstatus)
    return [json.dumps(row, sort_keys=True) for row in rows]


def _exitstatus(row):
    code = row.get("exitstatus")
    if type(code) is not int or not 0 <= code <= 255:
        raise ValueError("退出码无效")
    return code


def _duration(row):
    seconds = row.get("duration_seconds")
    if type(seconds) not in (int, float) or not 0 <= seconds <= sys.float_info.max:
        raise ValueError("时长无效")
    return seconds


def _add_phase(row, totals):
    when, kind = row.get("when"), row.get("report_kind")
    seconds = _duration(row)
    if (when not in PHASES or kind not in ("case", "subtest") or
            not isinstance(row.get("nodeid"), str) or not row["nodeid"] or
            row.get("outcome") not in ("passed", "failed", "skipped") or
            row.get("duration_status") != "measured"):
        raise ValueError("阶段记录无效")
    if kind == "case":
        totals[when] += seconds
        if not math.isfinite(totals[when]):
            raise ValueError("累计时长超出范围")


def aggregate_lens(lines):
    """Summarize phase times per start/finish pair. Never return raw report content."""
    sessions = []
    totals = terminal = None
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, TypeError, RecursionError):
            raise ValueError("报告行无法解析") from None
        if not isinstance(row, dict) or not row:
            raise ValueError("报告行必须是对象")
        event = row.get("event")
        if event == "start" and totals is None:
            totals = dict.fromkeys(PHASES, 0.0)
        elif totals is None or event == "start":
            raise ValueError("会话边界无效")
        elif event == "finish":
            code = _exitstatus(row)
            if terminal != code:
                raise ValueError("终止记录缺失或退出码不一致")
            sessions.append({"exitstatus": code, "phase_seconds": totals})
            totals = terminal = None
        elif terminal is not None:
            raise ValueError("终止记录后出现额外内容")
        elif event == "session_timing":
            _duration(row)
            if type(row.get("lost_records")) is not int or row["lost_records"] != 0:
                raise ValueError("会话存在丢失的记录")
            terminal = _exitstatus(row)
            expected = "finished" if terminal in (0, 1, 5) else "interrupted_or_error"
            if row.get("terminal") != expected:
                raise ValueError("终止标记与退出码不一致")
        elif event == "phase_timing":
            _add_phase(row, totals)
        elif event in ("session_identity", "collection_start", "collection_corpus",
                       "collection_timing", "collect_error"):
            continue
        # Outcome-only rows have no event. Their parent phase is already counted.
        elif ("event" in row or row.get("when") not in PHASES or not isinstance(row.get("nodeid"), str)
              or not row["nodeid"] or row.get("outcome") not in ("passed", "failed", "skipped", "xfail", "xpass")):
            raise ValueError("未知的报告行")
    if totals is not None or not sessions:
        raise ValueError("没有完整的会话")
    return {"dry_run": True, "sessions": sessions}


def main(argv):
    if argv != ["--diagnostic-summary"]:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        summary = aggregate_lens(sample_lines())
    except ValueError:
        print("样本报告无效", file=sys.stderr)
        return 2
    print(json.dumps(summary, sort_keys=True))
    return next((row["exitstatus"] for row in summary["sessions"] if row["exitstatus"]), 0)


def test_lens_summary_is_offline_and_deterministic(capsys, monkeypatch, tmp_path):
    unused = tmp_path / "unused"
    monkeypatch.setenv("LENS_REPORT", str(unused))
    assert main(["--diagnostic-summary"]) == 0
    first = capsys.readouterr().out
    assert main(["--diagnostic-summary"]) == 0
    assert capsys.readouterr().out == first
    assert json.loads(first) == {"dry_run": True, "sessions": [
        {"exitstatus": 0, "phase_seconds": {"setup": 0.125, "call": 0.5, "teardown": 0.125}}]}
    assert main([]) == 2
    assert not unused.exists()


def test_lens_diagnostic_preserves_failures_and_rejects_bad_reports(monkeypatch, capsys):
    rows = sample_lines() + sample_lines(1)
    monkeypatch.setitem(globals(), "sample_lines", lambda: rows)
    assert main(["--diagnostic-summary"]) == 1
    rows.append("invalid")
    assert main(["--diagnostic-summary"]) == 2
    assert "invalid" not in capsys.readouterr().err


def test_lens_excludes_subtests_and_separates_sessions():
    lines = sample_lines(1)
    child = dict(json.loads(lines[2]), report_kind="subtest")
    lines.insert(3, json.dumps(child))
    sessions = aggregate_lens(lines + sample_lines(2))["sessions"]
    assert [session["exitstatus"] for session in sessions] == [1, 2]
    assert [session["phase_seconds"]["call"] for session in sessions] == [0.5, 0.5]


@pytest.mark.parametrize("value", [None, True, -1, "0", float("inf"), float("nan"), 10**400])
def test_lens_rejects_malformed_durations_and_exit_codes(value):
    lines = sample_lines()
    for index, key in ((1, "duration_seconds"), (-2, "duration_seconds"), (-2, "exitstatus"), (-1, "exitstatus")):
        broken = lines.copy()
        broken[index] = json.dumps({**json.loads(lines[index]), key: value})
        with pytest.raises(ValueError):
            aggregate_lens(broken)


def test_lens_rejects_incomplete_or_malformed_evidence():
    lines = sample_lines()
    for patch in ({"lost_records": 1}, {"lost_records": False}, {"terminal": "interrupted_or_error"}):
        broken = lines.copy()
        broken[-2] = json.dumps({**json.loads(lines[-2]), **patch})
        with pytest.raises(ValueError):
            aggregate_lens(broken)
    for broken in ([], lines[:-1], lines[1:], lines[:1] + lines, lines[:-2] + lines[-1:],
                   lines[:-1] + sample_lines(1)[-1:], lines + lines[-1:]):
        with pytest.raises(ValueError):
            aggregate_lens(broken)
    for line in ("[", "[]", "null", "{}", '{"event":"unknown"}', '{"event":"phase_timing"}',
                 '{"event":"session_timing","lost_records":1,"exitstatus":0}'):
        with pytest.raises(ValueError):
            aggregate_lens([*lines[:-2], line, *lines[-2:]])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
