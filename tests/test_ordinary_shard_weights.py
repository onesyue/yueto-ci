"""Ordinary shard weights rebalance by measured duration and fall back to the stride."""
from __future__ import annotations

import importlib.util
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from pytest_shards.sharding import assign_ordinary
from pytest_shards.config import (
    ORDINARY_WEIGHT_MAX_AGE_SECONDS,
    ORDINARY_WEIGHT_NEAR_RUNS,
    ORDINARY_WEIGHT_SEARCH_LIMIT,
)
from pytest_shards.timing import (
    align_weights,
    artifact_names_from_listing,
    choose_weight_artifact,
    classify_duration_age,
    fetch_previous_ordinary_weights,
    load_weight_document,
    merge_weight_documents,
    previous_ordinary_weights_command,
    publish_ordinary_weights,
    resolve_ordinary_weights,
    select_ordinary_weight_artifacts,
    select_weight_artifact,
    weights_from_events,
)

WORKFLOW = (ROOT / ".github/workflows/build.yml").read_text()

FROZEN_NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)


def _created(delta=timedelta(0)):
    return (FROZEN_NOW + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def step(name):
    match = re.search(
        rf"^      - name: {re.escape(name)}\n(?P<body>(?:(?!^      - |^  [a-z]).*\n)*)",
        WORKFLOW, re.M)
    if match is None:
        raise AssertionError(name)
    body = match.group("body")
    script = re.search(r"^        run: \|\n((?:          .*\n|\n)*)", body, re.M)
    return body, textwrap.dedent(script.group(1)) if script else ""


def case(nodeid, seconds, kind="case", status="measured"):
    return {
        "event": "phase_timing", "schema": 1, "nodeid": nodeid, "when": "call",
        "report_kind": kind, "duration_status": status,
        "duration_seconds": seconds,
    }


class OrdinaryShardWeightTest(unittest.TestCase):
    def test_capacity_is_bounded_by_distinct_ordinary_modules(self):
        modules = ["tests/test_b.py", "tests/test_a.py"]
        for weights in (None, dict.fromkeys(modules, 10)):
            self.assertEqual(assign_ordinary(modules, 1, weights),
                             [{"id": "ordinary-000", "modules": sorted(modules)}])
            for count in (0, -1, 3, True, False, 1.5, "2", None):
                with self.subTest(count=count, weights=weights), self.assertRaisesRegex(
                        ValueError, "invalid shard capacity"):
                    assign_ordinary(modules, count, weights)
            with self.assertRaises(ValueError):
                assign_ordinary([], 1, weights)
            with self.assertRaises(ValueError):
                assign_ordinary(modules * 2, 2, weights)

    def test_stride_and_equal_weight_ties_ignore_input_order(self):
        modules = [f"tests/test_{i}.py" for i in range(5)]
        expected = [{"id": f"ordinary-{i:03d}", "modules": modules[i::2]} for i in range(2)]
        for order in (modules, modules[::-1], modules[2:] + modules[:2]):
            for weights in (None, dict.fromkeys(reversed(order), 7)):
                self.assertEqual(assign_ordinary(order, 2, weights), expected)

    def test_empty_and_malformed_timing_preserves_valid_neighbors_or_stride(self):
        module = "tests/test_a.py"
        events = self._events([])
        deep = b"[" * 2000 + b"0" + b"]" * 2000
        bad = [b"", b" \n", b"null", b"{bad", b"\xff", deep,
               b'{"tests/test_a.py":1,"tests/test_a.py":2}']
        for index, data in enumerate(bad):
            with self.subTest(index=index):
                events.write_bytes(data)
                self.assertIsNone(load_weight_document(events))
                self.assertIsNone(resolve_ordinary_weights([module], None, events))
        good = json.dumps(case(module + "::test_ok", 0.125)).encode()
        duplicate = good.replace(b'"duration_seconds":', b'"duration_seconds": 1, "duration_seconds":')
        events.write_bytes(b"\n".join([good, *bad, duplicate, good]))
        self.assertEqual(weights_from_events(events, [module]), {module: 250})
        self.assertEqual(resolve_ordinary_weights([module], {}, events.parent), {module: 250})

    def test_phase_order_does_not_change_rounding_at_half_a_millisecond(self):
        module = "tests/test_a.py"
        rows = [case(module + "::test_one", seconds) for seconds in (0.1, 0.2, 0.0005)]
        for order in (rows, rows[::-1]):
            self.assertEqual(weights_from_events(self._events(order), [module]), {module: 300})

    def test_stride_matches_module_index_and_weights_split_the_slow_group(self):
        modules = [f"tests/test_{index:02d}.py" for index in range(16)]
        count = 4
        stride = assign_ordinary(modules, count, None)
        self.assertEqual(
            [item["modules"] for item in stride],
            [modules[index::count] for index in range(count)])
        slow = set(modules[0::count])
        weights = {module: 1000 for module in modules}
        for rank, module in enumerate(sorted(slow)):
            weights[module] = 50000 - rank
        balanced = assign_ordinary(modules, count, weights)
        for item in balanced:
            self.assertEqual(len(slow.intersection(item["modules"])), 1)
        self.assertEqual(len(slow.intersection(stride[0]["modules"])), 4)

        def heaviest(plan):
            return max(sum(weights[module] for module in item["modules"]) for item in plan)

        self.assertLess(heaviest(balanced), heaviest(stride))

    def test_unmeasured_module_uses_the_lower_median_not_zero(self):
        modules = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py", "tests/test_d.py"]
        aligned = align_weights(modules + ["tests/test_e.py"], {
            "tests/test_a.py": 10, "tests/test_b.py": 20, "tests/test_c.py": 30,
            "tests/test_d.py": 40, "tests/test_unknown.py": 999,
        })
        self.assertEqual(aligned["tests/test_e.py"], 20)
        self.assertNotIn("tests/test_unknown.py", aligned)
        missing = align_weights(
            modules, {"tests/test_a.py": 10, "tests/test_b.py": 40, "tests/test_c.py": 0})
        self.assertEqual(missing["tests/test_c.py"], 10)
        self.assertEqual(missing["tests/test_d.py"], 10)
        self.assertIsNone(align_weights(modules, {}))
        self.assertIsNone(align_weights(modules, {"tests/test_a.py": 1.5}))
        self.assertIsNone(align_weights(modules, {"tests/test_a.py": True}))
        self.assertIsNone(align_weights(modules, ["tests/test_a.py"]))

    def test_events_sum_case_phases_and_skip_corrupt_subtests_and_reference_copies(self):
        ordinary = {"tests/test_a.py", "tests/test_b.py"}
        events = self._events([
            case("tests/test_a.py::test_one", 0.5),
            case("tests/test_a.py::test_one", 0.25),
            case("tests/test_a.py::test_one", 20, kind="subtest"),
            case("tests/test_a.py::test_one", 9, status="unavailable"),
            case("tests/test_b.py::test_two", 0.0004),
            case("tests/test_other.py::test_three", 30),
            "{not json",
        ])
        self.assertEqual(weights_from_events(events, ordinary), {
            "tests/test_a.py": 750, "tests/test_b.py": 1,
        })
        self.assertEqual(weights_from_events(events.parent / "missing.jsonl", ordinary), {})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write(root / "ops-shard-9-1-ordinary-000" / "events.jsonl", [
                case("tests/test_a.py::test_one", 1.5),
            ])
            self._write(root / "ops-shard-9-1-reference-ordinary-000" / "events.jsonl", [
                case("tests/test_a.py::test_one", 50),
            ])
            self._write(root / "ops-shard-9-1-serial" / "events.jsonl", [
                case("tests/test_b.py::test_two", 40),
            ])
            output = root / "ordinary-weights.json"
            wrote = publish_ordinary_weights({
                "ops_plan": {"assignments": [
                    {"id": "ordinary-000", "modules": ["tests/test_a.py", "tests/test_b.py"]},
                    {"id": "serial", "modules": ["tests/test_c.py"]},
                ]},
            }, root, output)
            self.assertTrue(wrote)
            self.assertEqual(json.loads(output.read_text()), {"tests/test_a.py": 1500})
            self.assertFalse(publish_ordinary_weights(
                {"ops_plan": {"assignments": []}}, root / "missing", output))

    def test_artifact_choice_prefers_weights_and_a_fetch_failure_keeps_the_stride(self):
        self.assertEqual(choose_weight_artifact([
            "yueops-pytest-timing-11-1", "ops-ordinary-weights-10-1", "unrelated",
        ]), "ops-ordinary-weights-10-1")
        self.assertEqual(
            choose_weight_artifact(["yueops-pytest-timing-11-1"]),
            "yueops-pytest-timing-11-1")
        self.assertIsNone(choose_weight_artifact(["unrelated"]))
        self.assertEqual(select_weight_artifact([
            (11, ["yueops-pytest-timing-11-1"]),
            (10, ["ops-ordinary-weights-10-1"]),
        ]), (10, "ops-ordinary-weights-10-1"))
        self.assertEqual(select_weight_artifact([
            (12, ["ops-ordinary-weights-12-1"]),
            (11, ["ops-ordinary-weights-11-1"]),
        ]), (12, "ops-ordinary-weights-12-1"))
        self.assertEqual(select_ordinary_weight_artifacts([
            (12, ["ops-ordinary-weights-12-1"]),
            (11, ["yueops-pytest-timing-11-1", "ops-ordinary-weights-11-1"]),
            (10, "not-a-list"),
        ]), [
            (12, "ops-ordinary-weights-12-1"),
            (11, "ops-ordinary-weights-11-1"),
        ])
        self.assertEqual(artifact_names_from_listing(
            "ops-ordinary-weights-11-1\ttrue\nyueops-pytest-timing-11-1\tfalse\n"),
            ["yueops-pytest-timing-11-1"])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "weights.json"
            timing = root / "timing"
            status, reason = fetch_previous_ordinary_weights(
                output, timing, runner=lambda _argv: (1, "", ""))
            self.assertEqual((status, reason), ("stride", "run list failed"))
            self.assertFalse(output.exists())
            captured = io.StringIO()
            args = type("Args", (), {"output": output, "timing_output": timing})()
            with contextlib.redirect_stderr(captured):
                code = previous_ordinary_weights_command(
                    args, runner=lambda _argv: (1, "", ""))
            self.assertEqual(code, 0)
            self.assertIn("ORDINARY_WEIGHTS: stride (run list failed)", captured.getvalue())

            def runner(argv):
                if argv[1:3] == ["run", "list"]:
                    return 0, json.dumps([
                        {"databaseId": 11, "createdAt": _created()},
                        {"databaseId": "10"},
                    ]), ""
                if argv[1] == "api" and "/runs/11/" in argv[3]:
                    return 0, "ops-ordinary-weights-11-1\ttrue\nyueops-pytest-timing-11-1\tfalse\n", ""
                if argv[1:3] == ["run", "download"]:
                    self.assertIn("yueops-pytest-timing-11-1", argv)
                    dest = Path(argv[argv.index("-D") + 1])
                    dest.mkdir(parents=True, exist_ok=True)
                    (dest / "events.jsonl").write_text(json.dumps(case("tests/test_a.py::test_one", 1)) + "\n")
                    return 0, "", ""
                return 1, "", ""

            status, _reason = fetch_previous_ordinary_weights(
                output, timing, runner=runner, now=FROZEN_NOW)
            self.assertEqual(status, "timed-events")
            self.assertTrue((timing / "events.jsonl").is_file())
            self.assertFalse(output.exists())

            def weights_runner(argv):
                if argv[1:3] == ["run", "list"]:
                    return 0, json.dumps([
                        {"databaseId": 11, "createdAt": _created()},
                        {"databaseId": 10, "createdAt": _created()},
                    ]), ""
                if argv[1] == "api" and "/runs/11/" in argv[3]:
                    return 0, "yueops-pytest-timing-11-1\tfalse\n", ""
                if argv[1] == "api" and "/runs/10/" in argv[3]:
                    return 0, "ops-ordinary-weights-10-1\tfalse\n", ""
                if argv[1:3] == ["run", "download"]:
                    self.assertIn("ops-ordinary-weights-10-1", argv)
                    dest = Path(argv[argv.index("-D") + 1])
                    dest.mkdir(parents=True, exist_ok=True)
                    (dest / "ordinary-weights.json").write_text("{")
                    return 0, "", ""
                return 1, "", ""

            status, reason = fetch_previous_ordinary_weights(
                output, timing, runner=weights_runner, now=FROZEN_NOW)
            self.assertEqual(status, "stride")
            self.assertEqual(
                reason,
                "ordinary weights file unusable; source_run=10 age=0s runs_behind=1")

    def test_merged_history_keeps_the_slower_sample_and_separates_it(self):
        modules = [f"tests/test_{index:02d}.py" for index in range(6)]
        latest = dict.fromkeys(modules, 1000)
        latest[modules[0]] = 100
        earlier = dict.fromkeys(modules, 1000)
        earlier[modules[0]] = 9000
        merged = merge_weight_documents([
            latest, earlier, {}, {"tests/test_00.py": 0, "tests/test_01.py": True},
        ])
        self.assertEqual(merged[modules[0]], 9000)
        self.assertEqual(merged[modules[1]], 1000)
        self.assertNotIn(True, merged.values())
        self.assertIsNone(merge_weight_documents([{}, {"tests/test_00.py": 0}, []]))
        outcome = dict.fromkeys(modules, 1000)
        outcome[modules[0]] = 9000

        def peak(plan):
            return max(sum(outcome[module] for module in item["modules"]) for item in plan)

        hidden = assign_ordinary(modules, 3, latest)
        revealed = assign_ordinary(modules, 3, merged)
        self.assertLess(peak(revealed), peak(hidden))
        heavy = next(item for item in revealed if modules[0] in item["modules"])
        self.assertEqual(heavy["modules"], [modules[0]])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "weights.json"
            timing = root / "timing"
            files = {
                12: {"tests/test_a.py": 100, "tests/test_b.py": 4000},
                11: {"tests/test_a.py": 2500, "tests/test_b.py": 100, "tests/test_c.py": 0},
            }

            def runner(argv):
                if argv[1:3] == ["run", "list"]:
                    return 0, json.dumps([
                        {"databaseId": 12, "createdAt": _created()},
                        {"databaseId": 11, "createdAt": _created()},
                    ]), ""
                if argv[1] == "api" and "/runs/12/" in argv[3]:
                    return 0, "ops-ordinary-weights-12-1\tfalse\n", ""
                if argv[1] == "api" and "/runs/11/" in argv[3]:
                    return 0, (
                        "ops-ordinary-weights-11-1\tfalse\n"
                        "yueops-pytest-timing-11-1\tfalse\n"
                    ), ""
                if argv[1:3] == ["run", "download"]:
                    run_id = int(argv[argv.index("download") + 1])
                    dest = Path(argv[argv.index("-D") + 1])
                    dest.mkdir(parents=True, exist_ok=True)
                    (dest / "ordinary-weights.json").write_text(json.dumps(files[run_id]))
                    return 0, "", ""
                return 1, "", ""

            status, reason = fetch_previous_ordinary_weights(
                output, timing, runner=runner, now=FROZEN_NOW)
            self.assertEqual(
                (status, reason), ("timed", "source_run=12 age=0s runs_behind=0"))
            self.assertEqual(json.loads(output.read_text()), {
                "tests/test_a.py": 2500, "tests/test_b.py": 4000,
            })
            self.assertFalse(timing.exists())

    def test_missing_gh_and_missing_admission_do_not_fail_the_command(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = dict(os.environ, PATH=str(root), PYTHONDONTWRITEBYTECODE="1")
            result = subprocess.run(
                [sys.executable, str(ROOT / "scripts/pytest-shards.py"), "previous-ordinary-weights",
                 "--output", str(root / "weights.json"), "--timing-output", str(root / "timing")],
                capture_output=True, text=True, env=env, timeout=20, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("ORDINARY_WEIGHTS: stride", result.stderr)
            self.assertNotIn("http", result.stderr.casefold())
            result = subprocess.run(
                [sys.executable, str(ROOT / "scripts/pytest-shards.py"), "publish-ordinary-weights",
                 "--admission", str(root / "missing.json"), "--evidence", str(root),
                 "--output", str(root / "ordinary-weights.json")],
                capture_output=True, text=True, env=env, timeout=20, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("ORDINARY_WEIGHTS: absent", result.stderr)
            self.assertFalse((root / "ordinary-weights.json").exists())

    def test_weight_fetch_stays_outside_the_executed_plan_script(self):
        fetch, _script = step("Read previous ordinary shard weights")
        _body, plan = step("Plan complete Ops jobs before collection")
        publish, _script = step("Publish ordinary shard weights")
        upload, _script = step("Upload ordinary shard weights")
        retain, _script = step("Retain complete validation verdict")
        self.assertIn("previous-ordinary-weights", fetch)
        self.assertIn("GH_TOKEN: ${{ github.token }}", fetch)
        self.assertNotIn("secrets.", fetch)
        self.assertNotIn("gh ", plan)
        self.assertIn("scripts/pytest-shards.py expand", plan)
        self.assertIn("--weights", plan)
        self.assertIn("--timing", plan)
        self.assertIn("publish-ordinary-weights", publish)
        self.assertIn("actions/upload-artifact@043fb46d1a93c77aae656e7c1c64a875d1fc6a0a", upload)
        self.assertIn("if-no-files-found: warn", upload)
        self.assertIn("ops-ordinary-weights-${{ github.run_id }}-${{ github.run_attempt }}", upload)
        self.assertIn("if-no-files-found: error", retain)
        self.assertNotIn("if:", retain)
        self.assertLess(WORKFLOW.index("- name: Read previous ordinary shard weights"),
                        WORKFLOW.index("- name: Plan complete Ops jobs before collection"))
        self.assertLess(WORKFLOW.index("- name: Publish ordinary shard weights"),
                        WORKFLOW.index("- name: Retain complete validation verdict"))

    def _duration_runner(self, runs, listings, files=None, forbidden=()):
        files = files or {}
        forbidden = set(forbidden)

        def runner(argv):
            if argv[1:3] == ["run", "list"]:
                self.assertEqual(
                    argv[argv.index("-L") + 1], str(ORDINARY_WEIGHT_SEARCH_LIMIT))
                self.assertIn("createdAt", argv[argv.index("--json") + 1])
                return 0, json.dumps(runs), ""
            if argv[1] == "api":
                path = argv[3]
                run_id = int(path.split("/runs/", 1)[1].split("/", 1)[0])
                return 0, listings.get(run_id, ""), ""
            if argv[1:3] == ["run", "download"]:
                run_id = int(argv[argv.index("download") + 1])
                self.assertNotIn(run_id, forbidden)
                dest = Path(argv[argv.index("-D") + 1])
                dest.mkdir(parents=True, exist_ok=True)
                filename, body = files[run_id]
                (dest / filename).write_text(body)
                return 0, "", ""
            return 1, "", ""

        return runner

    def _fetch_duration(self, runner):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        output = root / "weights.json"
        timing = root / "timing"
        status, reason = fetch_previous_ordinary_weights(
            output, timing, runner=runner, now=FROZEN_NOW)
        captured = io.StringIO()
        args = type("Args", (), {"output": output, "timing_output": timing})()
        with contextlib.redirect_stderr(captured):
            code = previous_ordinary_weights_command(
                args, runner=runner, now=FROZEN_NOW)
        self.assertEqual(code, 0)
        self.assertIn(f"ORDINARY_WEIGHTS: {status} ({reason})", captured.getvalue())
        return output, timing, status, reason

    def test_frozen_clock_marks_fresh_refreshed_and_unusable_ages(self):
        now = FROZEN_NOW

        def age(when):
            return int((now - when).total_seconds())

        self.assertEqual(classify_duration_age(0, age(now - timedelta(hours=1))), "fresh")
        self.assertEqual(
            classify_duration_age(0, ORDINARY_WEIGHT_MAX_AGE_SECONDS), "fresh")
        self.assertEqual(classify_duration_age(
            ORDINARY_WEIGHT_NEAR_RUNS, age(now - timedelta(hours=3))), "refreshed")
        self.assertEqual(
            classify_duration_age(0, ORDINARY_WEIGHT_MAX_AGE_SECONDS + 1), "unusable")
        self.assertEqual(classify_duration_age(0, -1), "unusable")
        self.assertEqual(classify_duration_age(-1, 0), "unusable")
        self.assertEqual(classify_duration_age(True, 0), "unusable")

    def test_fresh_duration_names_the_source_run_and_keeps_a_recent_slow_sample(self):
        runs = [
            {"databaseId": 70, "createdAt": _created(-timedelta(minutes=30))},
            {"databaseId": 69, "createdAt": _created(-timedelta(hours=2))},
        ]
        listings = {
            70: "ops-ordinary-weights-70-1\tfalse\n",
            69: "ops-ordinary-weights-69-1\tfalse\n",
        }
        files = {
            70: ("ordinary-weights.json", json.dumps({
                "tests/test_a.py": 100, "tests/test_b.py": 100,
            })),
            69: ("ordinary-weights.json", json.dumps({
                "tests/test_a.py": 9000, "tests/test_b.py": 100,
            })),
        }
        output, timing, status, reason = self._fetch_duration(
            self._duration_runner(runs, listings, files))
        self.assertEqual(status, "timed")
        self.assertEqual(reason, "source_run=70 age=1800s runs_behind=0")
        written = json.loads(output.read_text())
        self.assertEqual(written, {"tests/test_a.py": 9000, "tests/test_b.py": 100})
        self.assertTrue(all(type(value) is int for value in written.values()))
        self.assertNotIn("source_run", output.read_text())
        self.assertFalse(timing.exists())

        bound = ORDINARY_WEIGHT_MAX_AGE_SECONDS
        output, _timing, status, reason = self._fetch_duration(self._duration_runner(
            [{"databaseId": 71, "createdAt": _created(-timedelta(seconds=bound))}],
            {71: "ops-ordinary-weights-71-1\tfalse\n"},
            {71: ("ordinary-weights.json", json.dumps({"tests/test_a.py": 5}))},
        ))
        self.assertEqual(status, "timed")
        self.assertEqual(reason, f"source_run=71 age={bound}s runs_behind=0")
        self.assertEqual(json.loads(output.read_text()), {"tests/test_a.py": 5})

    def test_stale_duration_refreshes_from_the_newest_validation_artifact(self):
        near = ORDINARY_WEIGHT_NEAR_RUNS
        runs = [
            {"databaseId": 1000 - index, "createdAt": _created(-timedelta(hours=1))}
            for index in range(near)
        ]
        runs.append({"databaseId": 50, "createdAt": _created(-timedelta(hours=3))})
        runs.append({
            "databaseId": 49,
            "createdAt": _created(-timedelta(seconds=ORDINARY_WEIGHT_MAX_AGE_SECONDS + 1)),
        })
        listings = {run["databaseId"]: "" for run in runs}
        listings[50] = "ops-ordinary-weights-50-1\tfalse\n"
        listings[49] = "ops-ordinary-weights-49-1\tfalse\n"
        files = {
            50: ("ordinary-weights.json", json.dumps({"tests/test_a.py": 100})),
            49: ("ordinary-weights.json", json.dumps({"tests/test_a.py": 999999})),
        }
        output, timing, status, reason = self._fetch_duration(self._duration_runner(
            runs, listings, files, forbidden={49}))
        self.assertEqual(status, "refreshed")
        self.assertEqual(reason, f"source_run=50 age=10800s runs_behind={near}")
        self.assertEqual(json.loads(output.read_text()), {"tests/test_a.py": 100})
        self.assertNotIn("999999", output.read_text())
        self.assertNotIn("source_run", output.read_text())
        self.assertFalse(timing.exists())

    def test_unusable_duration_keeps_the_stride_and_names_the_source(self):
        age = ORDINARY_WEIGHT_MAX_AGE_SECONDS + 1
        output, timing, status, reason = self._fetch_duration(self._duration_runner(
            [{"databaseId": 50, "createdAt": _created(-timedelta(seconds=age))}],
            {50: "ops-ordinary-weights-50-1\tfalse\n"},
            forbidden={50},
        ))
        self.assertEqual(status, "stride")
        self.assertEqual(reason, f"stale source_run=50 age={age}s runs_behind=0")
        self.assertFalse(output.exists())
        self.assertFalse(timing.exists())

    def _events(self, rows):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "events.jsonl"
        self._write(path, rows)
        return path

    def _write(self, path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        for row in rows:
            lines.append(row if isinstance(row, str) else json.dumps(row))
        path.write_text("".join(line + "\n" for line in lines))




if __name__ == "__main__":
    unittest.main()
