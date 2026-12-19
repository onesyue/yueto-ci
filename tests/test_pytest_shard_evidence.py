"""Synthetic edge cases for the planner's optional weights and required evidence."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.pytest_shards.cli import materialize_split_reference
from scripts.pytest_shards.collection import (
    _normalize_pytest_argv,
    _require_corpus,
    join_reference_collections,
    require_reference_join,
)
from scripts.pytest_shards.skip_baseline import collection_skips
from scripts.pytest_shards.skip_report import central_runner_observes_skip
from scripts.pytest_shards.support import sha
from scripts.pytest_shards.timing import (
    load_timing,
    resolve_ordinary_weights,
    weights_from_events,
)

MODULE = "tests/test_example.py"
CASE = MODULE + "::test_example"


def corpus(nodes):
    return {
        "event": "collection_corpus",
        "scope": "controller_selected",
        "session_id": "fixture",
        "nodeids": nodes,
        "count": len(nodes),
        "ordered_nodeids_sha256": sha(json.dumps(nodes, ensure_ascii=False).encode()),
    }


class ShardEvidence(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name)

    def test_exact_union_checks_duplicates_and_equal_size_substitutions(self):
        part = {"nodeids": [CASE], "collection_skips": {}}
        with self.assertRaisesRegex(ValueError, "duplicate node id"):
            join_reference_collections([part, part])
        with self.assertRaisesRegex(ValueError, "duplicate reference"):
            require_reference_join([part], [CASE, CASE], {})
        with self.assertRaisesRegex(ValueError, "missing node id"):
            require_reference_join([part], [CASE + "_other"], {})
        with self.assertRaisesRegex(ValueError, "extra node id"):
            require_reference_join([part], [], {})
        skipped = {"nodeids": [], "collection_skips": {MODULE: "fixture"}}
        with self.assertRaisesRegex(ValueError, "duplicate collection skip"):
            join_reference_collections([skipped, skipped])
        with self.assertRaises(ValueError):
            _normalize_pytest_argv([], False, False, [MODULE])
        for bad in (corpus([""]), corpus([CASE]) | {"count": True}):
            with self.assertRaisesRegex(ValueError, "invalid selected corpus"):
                _require_corpus(bad)

    def test_collection_failure_cannot_hide_behind_zero_junit_counters(self):
        xml = self.output / "pytest.xml"
        for child in (
            "<failure/>",
            "<error/>",
            '<skipped message="collection skipped">[</skipped>',
        ):
            xml.write_text(
                '<testsuites><testsuite failures="0" errors="0">'
                '<testcase name="tests.test_example" classname="">'
                + child
                + "</testcase></testsuite></testsuites>"
            )
            with self.assertRaises(ValueError):
                collection_skips(xml, {MODULE})
        xml.write_text("<testsuites>")
        with self.assertRaisesRegex(ValueError, "invalid JUnit"):
            collection_skips(xml, {MODULE})

    def test_split_merge_never_discards_a_rejection_or_follows_a_link(self):
        src = self.output / "reference"
        src.mkdir()
        rejected = src / "rejected.json"
        rejected.symlink_to(src / "absent")
        args = ({"reference-serial": src}, [{"id": "serial", "modules": [MODULE]}])
        with self.assertRaisesRegex(ValueError, "rejected execution"):
            materialize_split_reference(*args, self.output / "rejected")
        rejected.unlink()
        (src / "parts").symlink_to(src)
        with self.assertRaisesRegex(ValueError, "symlink reference part"):
            materialize_split_reference(*args, self.output / "linked")

    def test_conditional_marks_do_not_hide_skip_drift(self):
        for mark, expected in (
            ("skip", True),
            ("xfail", True),
            ("skipif(condition=True, reason='fixture')", True),
            ("skipif(condition=False, reason='fixture')", False),
            ("xfail(condition=False, reason='fixture')", False),
            ("skipif(condition=unknown, reason='fixture')", True),
            ("skipif(False, True, reason='fixture')", True),
        ):
            with self.subTest(mark=mark):
                source = f"@pytest.mark.{mark}\ndef test_example(): pass\n"
                self.assertIs(central_runner_observes_skip(source, CASE), expected)

    def test_unrepresentable_timing_preserves_valid_samples_or_stride(self):
        events = self.output / "events.jsonl"
        other = "tests/test_other.py"

        def row(module, seconds):
            return (
                json.dumps(
                    {
                        "event": "phase_timing",
                        "report_kind": "case",
                        "nodeid": module + "::test",
                        "duration_status": "measured",
                        "duration_seconds": seconds,
                    }
                )
                + "\n"
            )

        invalid = "".join(row(MODULE, n) for n in (10**400, 1e308, 1e305, 1e305))
        invalid += '{"duration_seconds":' + "9" * 5000 + "}\n"
        events.write_text(invalid)
        self.assertIsNone(resolve_ordinary_weights([MODULE, other], None, events))
        events.write_text(invalid + row(other, 0.25))
        self.assertEqual(weights_from_events(events, [MODULE, other]), {other: 250})
        self.assertEqual(
            resolve_ordinary_weights([MODULE, other], None, events),
            {MODULE: 250, other: 250},
        )

    def test_partial_timing_for_duplicate_corpus_and_invalid_records(self):
        timing = load_timing()
        for name, value in (
            ("exit-code", "0"),
            ("start-unix-ns", "1"),
            ("finish-unix-ns", "2"),
        ):
            (self.output / f"pytest-{name}.txt").write_text(value)
        metadata = self.output / "metadata.json"
        metadata.write_text('{"invocation_id":"prepared"}')
        identity = {
            "event": "session_identity",
            "session_id": "fixture",
            "executor": "serial",
            "invocation_id": "prepared",
        }
        terminal = {
            "event": "session_timing",
            "session_id": "fixture",
            "lost_records": 0,
            "terminal": "finished",
            "exitstatus": 0,
        }
        phase = {
            "event": "phase_timing",
            "report_kind": "case",
            "nodeid": CASE,
            "duration_seconds": 0.5,
            "duration_status": "measured",
            "outcome": "passed",
        }

        def inspect(
            selected, *, prepared=identity, finish=terminal, call=None, extra=()
        ):
            rows = [
                {"event": "start"},
                prepared,
                selected,
                {
                    "event": "collection_timing",
                    "session_id": "fixture",
                    "status": "finished",
                },
                phase | {"when": "setup"},
                call or phase | {"when": "call"},
                phase | {"when": "teardown"},
                *extra,
                finish,
                {"event": "finish", "exitstatus": 0},
            ]
            (self.output / "events.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in rows)
            )
            return timing.inspect(self.output)["evidence_status"]

        valid = corpus([CASE])
        self.assertEqual(inspect(valid), "COMPLETE")
        self.assertEqual(inspect(corpus([CASE, CASE])), "PARTIAL")
        self.assertEqual(inspect(valid | {"count": True}), "PARTIAL")
        self.assertEqual(inspect(valid | {"nodeids": [None]}), "PARTIAL")
        self.assertEqual(inspect(valid | {"session_id": "other"}), "PARTIAL")
        self.assertEqual(inspect(valid, finish=terminal | {"exitstatus": 1}), "PARTIAL")
        self.assertEqual(inspect(valid, call=phase), "PARTIAL")
        self.assertEqual(
            inspect(valid, call=phase | {"when": "call", "duration_seconds": 10**400}),
            "PARTIAL",
        )
        self.assertEqual(inspect(valid, extra=[None]), "PARTIAL")
        huge = phase | {"when": "call", "duration_seconds": 1e308}
        self.assertEqual(inspect(valid, call=huge, extra=[huge]), "PARTIAL")
        self.assertIn("case duration overflow", timing.inspect(self.output)["problems"])
        finish = self.output / "pytest-finish-unix-ns.txt"
        finish.write_text(str(10**400))
        self.assertEqual(inspect(valid), "PARTIAL")
        finish.write_text("2")
        metadata.write_text("{}")
        self.assertEqual(
            inspect(valid, prepared=identity | {"invocation_id": None}), "PARTIAL"
        )
        metadata.write_text("[]")
        self.assertEqual(inspect(valid), "PARTIAL")
