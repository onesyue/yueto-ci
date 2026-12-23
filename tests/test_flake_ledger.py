"""Flake ledger over fixture JUnit and pytest artifacts, with a frozen clock."""

import importlib.util
import io
import json
import sys
import unittest
from contextlib import redirect_stderr
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("flake_ledger_under_test", ROOT / "scripts" / "flake-ledger.py")
assert SPEC and SPEC.loader
LEDGER = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = LEDGER
SPEC.loader.exec_module(LEDGER)

NOW = "2026-12-23T12:00:00Z"
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_WORKFLOW = "c" * 40
NODE = "tests/test_mod.py::test_case"
SENTINEL = "SENTINEL_SHOULD_NOT_LEAK"


def ns(stamp: str) -> str:
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return str(int(parsed.timestamp()) * 1_000_000_000)


class FlakeLedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.artifacts = self.root / "artifacts"
        self.output = self.root / "out"
        self.artifacts.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def invoke(self, now=NOW):
        err = io.StringIO()
        with redirect_stderr(err):
            code = LEDGER.main([
                "--artifacts", str(self.artifacts), "--output", str(self.output), "--now", now,
            ])
        return code, err.getvalue()

    def ledger(self, now=NOW):
        code, err = self.invoke(now)
        self.assertEqual(code, 0, err)
        self.assertNotIn(SENTINEL, err)
        document = json.loads((self.output / "ledger.json").read_text())
        rendered = (self.output / "ledger.md").read_text()
        self.assertNotIn(SENTINEL, rendered)
        self.assertNotIn(SENTINEL, (self.output / "ledger.json").read_text())
        return document, rendered

    def junit(self, cases):
        body = ["<?xml version=\"1.0\" encoding=\"utf-8\"?>", "<testsuites>", "<testsuite>"]
        for classname, name, status, file_attr in cases:
            attrs = f'classname="{classname}" name="{name}"'
            if file_attr:
                attrs += f' file="{file_attr}"'
            if status == "passed":
                body.append(f"<testcase {attrs}/>")
            elif status == "failed":
                body.append(
                    f"<testcase {attrs}><failure message=\"assert\">{SENTINEL}</failure></testcase>"
                )
            elif status == "error":
                body.append(f"<testcase {attrs}><error message=\"setup\">{SENTINEL}</error></testcase>")
            else:
                body.append(f"<testcase {attrs}><skipped message=\"collection skipped\"/></testcase>")
        body.extend(["</testsuite>", "</testsuites>", ""])
        return "\n".join(body)

    def add_junit(self, folder, cases, **identity):
        path = self.artifacts / folder
        path.mkdir(parents=True)
        (path / "run.json").write_text(json.dumps({"schema": 1, **identity}) + "\n")
        (path / "pytest.xml").write_text(self.junit(cases))
        return path

    def add_events(self, folder, rows, *, metadata=None, finish=None, selection=None, run=None):
        path = self.artifacts / folder
        path.mkdir(parents=True)
        if run is not None:
            (path / "run.json").write_text(json.dumps({"schema": 1, **run}) + "\n")
        if metadata is not None:
            (path / "metadata.json").write_text(json.dumps(metadata) + "\n")
        if selection is not None:
            (path / "selection.json").write_text(json.dumps(selection) + "\n")
        if finish is not None:
            (path / "pytest-finish-unix-ns.txt").write_text(ns(finish) + "\n")
        lines = []
        for nodeid, outcome, when in rows:
            lines.append(json.dumps({
                "nodeid": nodeid, "outcome": outcome, "reason": SENTINEL, "when": when,
            }, sort_keys=True))
        (path / "events.jsonl").write_text("\n".join(lines) + "\n")
        return path

    def test_junit_fail_then_pass_is_one_flake_on_the_pass_day(self):
        failed = [
            ("tests.test_mod", "test_case", "failed", None),
            ("tests.test_mod", "test_stable", "failed", None),
            ("tests.test_mod", "test_ok", "passed", None),
        ]
        passed = [
            ("tests.test_mod", "test_case", "passed", None),
            ("tests.test_mod", "test_stable", "failed", None),
            ("tests.test_mod", "test_ok", "passed", None),
        ]
        self.add_junit("fail", failed, commit=SHA_A, job="validate", run_id="10", attempt="1",
                       finished_at="2026-12-22T23:10:00Z")
        self.add_junit("pass", passed, commit=SHA_A, job="validate", run_id="10", attempt="2",
                       finished_at="2026-12-23T01:10:00Z")
        self.add_junit("again", [("tests.test_mod", "test_case", "passed", None)],
                       commit=SHA_A, job="validate", run_id="10", attempt="3",
                       finished_at="2026-12-23T02:10:00Z")
        document, rendered = self.ledger()
        self.assertEqual(document["generated_at"], NOW)
        self.assertEqual([day["day"] for day in document["days"]], ["2026-12-23"])
        day = document["days"][0]
        self.assertEqual(day["repeated"], [])
        self.assertEqual(len(day["flakes"]), 1)
        flake = day["flakes"][0]
        self.assertEqual(flake["commit"], SHA_A)
        self.assertEqual(flake["job"], "validate")
        self.assertEqual(flake["nodeid"], NODE)
        self.assertEqual(flake["failures"], 1)
        self.assertEqual(flake["passes"], 2)
        self.assertEqual(flake["failed"]["attempt"], "1")
        self.assertEqual(flake["passed"]["attempt"], "2")
        self.assertEqual(day["counts"], [{
            "nodeid": NODE, "job": "validate", "flakes": 1, "failures": 1, "passes": 2,
        }])
        self.assertIn("| `tests/test_mod.py::test_case` | `validate` | 1 | 1 | 2 |", rendered)
        daily = json.loads((self.output / "days" / "2026-12-23.json").read_text())
        self.assertEqual(daily["generated_at"], NOW)
        self.assertEqual(daily["flakes"], day["flakes"])
        self.assertIn("Failed once, passed on rerun", (self.output / "days" / "2026-12-23.md").read_text())

    def test_reconstructed_class_nodeid_and_setup_error(self):
        failed = ("tests.test_mod.TestSuite", "test_case[fast]", "error", None)
        passed = ("tests.test_mod.TestSuite", "test_case[fast]", "passed", None)
        self.add_junit("fail", [failed], commit=SHA_A, job="validate", run_id="4", attempt="1",
                       finished_at="2026-12-23T01:00:00Z")
        self.add_junit("pass", [passed], commit=SHA_A, job="validate", run_id="4", attempt="2",
                       finished_at="2026-12-23T02:00:00Z")
        document, _rendered = self.ledger()
        self.assertEqual(
            document["days"][0]["flakes"][0]["nodeid"],
            "tests/test_mod.py::TestSuite::test_case[fast]",
        )
        self.assertEqual(
            LEDGER.nodeid_from_junit("tests.test_mod.TestSuite", "test_case[fast]", "tests/test_mod.py"),
            "tests/test_mod.py::TestSuite::test_case[fast]",
        )
        with self.assertRaises(LEDGER.LedgerError):
            LEDGER.nodeid_from_junit("other.module.TestSuite", "test_case", "tests/test_mod.py")

    def test_uploaded_pytest_artifact_uses_source_revision_role_and_finish_receipt(self):
        metadata = {
            "schema": 1,
            "prepared_at": "2026-12-23T01:00:00+00:00",
            "source_revision": SHA_A,
            "source_tracked_dirty": False,
            "identity": {
                "GITHUB_SHA": SHA_WORKFLOW,
                "GITHUB_RUN_ID": "100",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_JOB": "validate",
            },
        }
        passed = dict(metadata)
        passed["identity"] = dict(metadata["identity"], GITHUB_RUN_ATTEMPT="2")
        passed["prepared_at"] = "2026-12-23T00:30:00+00:00"
        self.add_events(
            "ops-shard-100-1-ordinary-01",
            [(NODE, "failed", "call")],
            metadata=metadata,
            finish="2026-12-23T02:00:00Z",
            selection={"assignment_id": "ordinary-01", "modules": ["tests"]},
        )
        self.add_events(
            "ops-shard-100-2-ordinary-01",
            [(NODE, "passed", "call")],
            metadata=passed,
            finish="2026-12-23T03:00:00Z",
            selection={"assignment_id": "ordinary-01"},
        )
        document, rendered = self.ledger()
        flake = document["days"][0]["flakes"][0]
        self.assertEqual(flake["commit"], SHA_A)
        self.assertNotEqual(flake["commit"], SHA_WORKFLOW)
        self.assertEqual(flake["job"], "validate/ordinary-01")
        self.assertEqual(flake["failed"]["finished_at"], "2026-12-23T02:00:00Z")
        self.assertEqual(flake["passed"]["finished_at"], "2026-12-23T03:00:00Z")
        self.assertIn("`validate/ordinary-01`", rendered)

    def test_phase_timing_setup_failure_and_workflow_sha_fallback(self):
        path = self.add_events("fail", [], run={
            "commit": SHA_A, "job": "validate", "run_id": "7", "attempt": "1",
            "finished_at": "2026-12-23T01:00:00Z",
        })
        (path / "events.jsonl").write_text(json.dumps({
            "event": "phase_timing", "nodeid": NODE, "outcome": "failed",
            "report_kind": "case", "when": "setup", "reason": SENTINEL,
        }) + "\n")
        self.add_events("pass", [(NODE, "passed", "call")], run={
            "commit": SHA_A, "job": "validate", "run_id": "7", "attempt": "2",
            "finished_at": "2026-12-23T02:00:00Z",
        })
        fallback = self.artifacts / "sha-only"
        fallback.mkdir()
        (fallback / "metadata.json").write_text(json.dumps({
            "identity": {"GITHUB_SHA": SHA_B, "GITHUB_RUN_ID": "8", "GITHUB_RUN_ATTEMPT": "1",
                         "GITHUB_JOB": "other"},
            "prepared_at": "2026-12-23T01:00:00Z",
        }) + "\n")
        (fallback / "events.jsonl").write_text(json.dumps({
            "nodeid": NODE, "outcome": "passed", "when": "call",
        }) + "\n")
        document, _rendered = self.ledger()
        flakes = document["days"][0]["flakes"]
        self.assertEqual(len(flakes), 1)
        self.assertEqual(flakes[0]["commit"], SHA_A)
        self.assertEqual(flakes[0]["failed"]["attempt"], "1")

    def test_pass_before_failure_different_commit_and_job_are_not_flakes(self):
        rows = [
            ("early-pass", SHA_A, "validate", "1", "2026-12-23T01:00:00Z", "passed"),
            ("later-fail", SHA_A, "validate", "2", "2026-12-23T02:00:00Z", "failed"),
            ("other-commit", SHA_B, "validate", "2", "2026-12-23T03:00:00Z", "passed"),
            ("other-job", SHA_A, "freshness", "2", "2026-12-23T03:00:00Z", "passed"),
            ("only-fail", SHA_A, "native", "1", "2026-12-23T01:00:00Z", "failed"),
        ]
        for folder, commit, job, attempt, stamp, status in rows:
            self.add_junit(folder, [("tests.test_mod", "test_case", status, None)],
                           commit=commit, job=job, run_id="3", attempt=attempt, finished_at=stamp)
        self.add_junit("only-fail-2", [("tests.test_mod", "test_case", "failed", None)],
                       commit=SHA_A, job="native", run_id="3", attempt="2",
                       finished_at="2026-12-23T04:00:00Z")
        document, _rendered = self.ledger()
        self.assertEqual(document["days"][0]["flakes"], [])
        self.assertEqual(document["days"][0]["repeated"], [])

    def test_skip_does_not_block_or_count_as_a_pass(self):
        self.add_events("fail", [(NODE, "failed", "call")], run={
            "commit": SHA_A, "job": "validate", "run_id": "5", "attempt": "1",
            "finished_at": "2026-12-23T01:00:00Z",
        })
        self.add_events("skip", [(NODE, "skipped", "call"), (NODE, "xfail", "call")], run={
            "commit": SHA_A, "job": "validate", "run_id": "5", "attempt": "2",
            "finished_at": "2026-12-23T02:00:00Z",
        })
        self.add_events("xpass", [(NODE, "xpass", "call")], run={
            "commit": SHA_A, "job": "validate", "run_id": "5", "attempt": "3",
            "finished_at": "2026-12-23T03:00:00Z",
        })
        document, _rendered = self.ledger()
        flake = document["days"][0]["flakes"][0]
        self.assertEqual(flake["passes"], 1)
        self.assertEqual(flake["passed"]["attempt"], "3")

    def test_repeated_failures_stay_out_of_the_flake_count(self):
        for attempt, status, hour in (("1", "failed", "01"), ("2", "failed", "02"), ("3", "passed", "03")):
            self.add_junit(attempt, [("tests.test_mod", "test_case", status, None)],
                           commit=SHA_A, job="validate", run_id="9", attempt=attempt,
                           finished_at=f"2026-12-23T{hour}:00:00Z")
        document, rendered = self.ledger()
        day = document["days"][0]
        self.assertEqual(day["flakes"], [])
        self.assertEqual(day["repeated"][0]["failures"], 2)
        self.assertEqual(day["repeated"][0]["passes"], 1)
        self.assertEqual(day["repeated_counts"][0]["flakes"], 1)
        self.assertIn("Failed more than once, then passed", rendered)
        self.assertIn("| `tests/test_mod.py::test_case` | `validate` | 1 | 2 | 1 |", rendered)

    def test_same_execution_merges_junit_and_events_without_a_flake(self):
        path = self.add_junit("once", [("tests.test_mod", "test_case", "failed", None)],
                              commit=SHA_A, job="validate", run_id="11", attempt="1",
                              finished_at="2026-12-23T01:00:00Z")
        (path / "events.jsonl").write_text(json.dumps({
            "nodeid": NODE, "outcome": "passed", "when": "call",
        }) + "\n")
        document, _rendered = self.ledger()
        self.assertEqual(document["days"][0]["flakes"], [])

    def test_earlier_timestamp_wins_over_attempt_number(self):
        self.add_junit("attempt-2", [("tests.test_mod", "test_case", "passed", None)],
                       commit=SHA_A, job="validate", run_id="12", attempt="2",
                       finished_at="2026-12-23T01:00:00Z")
        self.add_junit("attempt-1", [("tests.test_mod", "test_case", "failed", None)],
                       commit=SHA_A, job="validate", run_id="12", attempt="1",
                       finished_at="2026-12-23T02:00:00Z")
        document, _rendered = self.ledger()
        self.assertEqual(document["days"][0]["flakes"], [])

    def test_confirming_pass_on_the_previous_day_keeps_the_clock_day(self):
        self.add_junit("fail", [("tests.test_mod", "test_case", "failed", None)],
                       commit=SHA_A, job="validate", run_id="13", attempt="1",
                       finished_at="2026-12-22T22:00:00Z")
        self.add_junit("pass", [("tests.test_mod", "test_case", "passed", None)],
                       commit=SHA_A, job="validate", run_id="13", attempt="2",
                       finished_at="2026-12-22T23:00:00Z")
        document, _rendered = self.ledger()
        self.assertEqual([day["day"] for day in document["days"]], ["2026-12-22", "2026-12-23"])
        self.assertEqual(document["days"][0]["counts"][0]["flakes"], 1)
        self.assertEqual(document["days"][1]["flakes"], [])
        self.assertTrue((self.output / "days" / "2026-12-22.json").is_file())
        self.assertIn("None.", (self.output / "days" / "2026-12-23.md").read_text())

    def test_empty_tree_still_writes_the_frozen_day(self):
        document, rendered = self.ledger()
        self.assertEqual(document["days"][0]["day"], "2026-12-23")
        self.assertEqual(document["days"][0]["counts"], [])
        self.assertIn("None.", rendered)

    def test_collect_only_directory_does_not_hide_a_flake(self):
        empty = self.artifacts / "reference"
        empty.mkdir()
        (empty / "run.json").write_text(json.dumps({
            "schema": 1, "commit": SHA_A, "job": "reference", "run_id": "1", "attempt": "1",
            "finished_at": "2026-12-23T00:30:00Z",
        }) + "\n")
        (empty / "events.jsonl").write_text(json.dumps({"event": "start"}) + "\n")
        self.add_junit("fail", [("tests.test_mod", "test_case", "failed", None)],
                       commit=SHA_A, job="validate", run_id="14", attempt="1",
                       finished_at="2026-12-23T01:00:00Z")
        self.add_junit("pass", [("tests.test_mod", "test_case", "passed", None)],
                       commit=SHA_A, job="validate", run_id="14", attempt="2",
                       finished_at="2026-12-23T02:00:00Z")
        document, _rendered = self.ledger()
        self.assertEqual(len(document["days"][0]["flakes"]), 1)

    def test_unsafe_future_dirty_and_conflicting_inputs_fail_closed(self):
        hostile = self.artifacts / "bad"
        hostile.mkdir()
        (hostile / "run.json").write_text(json.dumps({
            "schema": 1, "commit": SHA_A, "job": "validate", "run_id": "1", "attempt": "1",
            "finished_at": "2026-12-23T01:00:00Z",
        }) + "\n")
        (hostile / "pytest.xml").write_text(f"<!DOCTYPE suite [<!ENTITY leak \"{SENTINEL}\">]><suite/>")
        code, err = self.invoke()
        self.assertEqual(code, 2)
        self.assertIn("unsafe junit", err)
        self.assertNotIn(SENTINEL, err)
        self.assertFalse((self.output / "ledger.json").exists())

        self.artifacts.joinpath("bad").rename(self.root / "held-bad")
        future = self.add_junit("future", [("tests.test_mod", "test_case", "failed", None)],
                                commit=SHA_A, job="validate", run_id="2", attempt="1",
                                finished_at="2026-12-23T13:00:00Z")
        code, err = self.invoke()
        self.assertEqual(code, 2)
        self.assertIn("newer than the clock", err)
        future.rename(self.root / "held-future")

        dirty = self.artifacts / "ops-shard-20-1-ordinary-01"
        dirty.mkdir()
        (dirty / "metadata.json").write_text(json.dumps({
            "source_revision": SHA_A, "source_tracked_dirty": True,
            "identity": {"GITHUB_RUN_ID": "20", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_JOB": "validate"},
            "prepared_at": "2026-12-23T01:00:00Z",
        }) + "\n")
        (dirty / "events.jsonl").write_text(json.dumps({"nodeid": NODE, "outcome": "failed", "when": "call"}) + "\n")
        code, err = self.invoke()
        self.assertEqual(code, 2)
        self.assertIn("dirty source", err)
        dirty.rename(self.root / "held-dirty")

        conflict = self.artifacts / "ops-shard-30-1-ordinary-01"
        conflict.mkdir()
        (conflict / "run.json").write_text(json.dumps({
            "schema": 1, "commit": SHA_A, "job": "validate", "run_id": "31", "attempt": "1",
            "finished_at": "2026-12-23T01:00:00Z",
        }) + "\n")
        (conflict / "pytest.xml").write_text(self.junit([("tests.test_mod", "test_case", "failed", None)]))
        code, err = self.invoke()
        self.assertEqual(code, 2)
        self.assertIn("conflicting run id", err)

    def test_symlink_results_and_directories_are_refused_or_ignored(self):
        real = self.root / "real"
        real.mkdir()
        (real / "pytest.xml").write_text("<!DOCTYPE x>")
        (self.artifacts / "linked").symlink_to(real, target_is_directory=True)
        self.add_junit("fail", [("tests.test_mod", "test_case", "failed", None)],
                       commit=SHA_A, job="validate", run_id="15", attempt="1",
                       finished_at="2026-12-23T01:00:00Z")
        self.add_junit("pass", [("tests.test_mod", "test_case", "passed", None)],
                       commit=SHA_A, job="validate", run_id="15", attempt="2",
                       finished_at="2026-12-23T02:00:00Z")
        document, _rendered = self.ledger()
        self.assertEqual(len(document["days"][0]["flakes"]), 1)

        leaked = self.artifacts / "alias"
        leaked.mkdir()
        target = leaked / "real.xml"
        target.write_text(self.junit([("tests.test_mod", "test_case", "passed", None)]))
        (leaked / "pytest.xml").symlink_to(target)
        (leaked / "run.json").write_text(json.dumps({
            "schema": 1, "commit": SHA_A, "job": "validate", "run_id": "16", "attempt": "1",
            "finished_at": "2026-12-23T01:00:00Z",
        }) + "\n")
        code, err = self.invoke()
        self.assertEqual(code, 2)
        self.assertIn("refusing symlink result: pytest.xml", err)

    def test_missing_arguments_exit_with_argparse_status(self):
        with self.assertRaises(SystemExit) as caught:
            LEDGER.main([])
        self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
