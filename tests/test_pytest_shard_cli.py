"""Offline CLI contracts against the local Git and pytest producer fixtures."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

import test_ops_shard_workflow as workflow
import test_pytest_shards as fixtures

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.pytest_shards.cli import expand
from scripts.pytest_shards.collection import (
    require_reference_join,
    require_shard_indices,
)
from scripts.pytest_shards.sharding import validate_plan
from scripts.pytest_shards.support import encoded, sha


class ShardDiagnostics(unittest.TestCase):
    def invoke(self, fixture, *args, code=0):
        # The producer and its selection receipt must name the same interpreter.
        python = fixture.source / ".venv/bin/python" if args[0] == "run" else sys.executable
        result = subprocess.run(
            [
                python,
                fixture.policy / "scripts/pytest-shards.py",
                *args,
                "--diagnostics-json",
            ],
            cwd=fixture.source,
            env=fixture.env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["exit_code"], code)
        self.assertFalse(report["release_acceptance"])
        for secret in (
            str(fixture.base),
            "PRIVATE",
            "tests/",
            "fixture-image",
            "sha256",
            "::",
        ):
            self.assertNotIn(secret, result.stdout)
        return report

    def fixture(self):
        fixture = fixtures.ShardPrimitives()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture

    def test_plan_counts_modules_without_claiming_a_collection(self):
        fixture = self.fixture()
        path = fixture.base / "PRIVATE.json"
        path.write_text(json.dumps(fixture.context | {"runner_image": "PRIVATE"}))
        args = ("plan", "--source", fixture.source, "--context", path, "--shards")
        report = self.invoke(fixture, *args, "2", "--serial-module", "tests/test_c.py")
        self.assertEqual(report["module_counts"], {"ordinary-000": 2, "ordinary-001": 1, "serial": 1})
        self.assertIsNone(report["collected_count"])
        self.assertIsNone(report["imbalance_ratio"])
        self.assertIsNone(report["duration_balance"])
        self.assertEqual(report["artifacts"], {"load": "loaded", "save": "not_requested"})
        self.assertEqual(report["config_overrides"], ["serial_module"])
        for value, code in (("0", 1), ("-1", 1), ("5", 1), ("PRIVATE", 2)):
            with self.subTest(value=value):
                self.invoke(fixture, *args, value, code=code)

    def test_plan_duration_balance_uses_only_ordinary_time_and_keeps_plan_sealed(self):
        fixture = self.fixture()
        context = fixture.base / "PRIVATE.json"
        context.write_text(json.dumps(fixture.context))
        events = fixture.base / "PRIVATE.jsonl"
        samples = {"tests/test_a.py": 0.9, "tests/test_b é.py": 0.1,
                   "tests/test_skip_module.py": 0.2, "tests/test_c.py": 20}
        events.write_text("bad row\n" + "".join(
            json.dumps({"event": "phase_timing", "report_kind": "case",
                        "nodeid": module + "::test_PRIVATE", "duration_status": "measured",
                        "duration_seconds": seconds}) + "\n"
            for module, seconds in samples.items()))
        args = ("plan", "--source", fixture.source, "--context", context,
                "--timing", events, "--serial-module", "tests/test_c.py", "--shards")
        report = self.invoke(fixture, *args, "2")
        self.assertTrue(report["weighted"])
        self.assertIsNone(report["imbalance_ratio"])
        self.assertEqual(report["duration_balance"], {
            "shard_ms": {"ordinary-000": 900, "ordinary-001": 300},
            "min_ms": 300, "max_ms": 900, "spread_ms": 600, "imbalance_ratio": 1.5,
        })
        single = self.invoke(fixture, *args, "1")["duration_balance"]
        self.assertEqual(single["shard_ms"], {"ordinary-000": 1200})
        self.assertEqual(single["spread_ms"], 0)
        self.assertEqual(single["imbalance_ratio"], 1.0)

        raw = subprocess.check_output(
            [sys.executable, fixture.policy / "scripts/pytest-shards.py", *args, "2"],
            cwd=fixture.source, env=fixture.env, timeout=30,
        )
        plan = validate_plan(json.loads(raw))
        self.assertEqual(plan["assignments"][0]["modules"], ["tests/test_a.py"])
        events.write_bytes(b"")
        self.assertIsNone(self.invoke(fixture, *args, "2")["duration_balance"])
        weights = fixture.base / "PRIVATE-weights.json"
        weights.write_text('{"tests/test_a.py":' + "9" * 4300 + "}")
        fallback = self.invoke(fixture, *args, "1", "--weights", weights)
        self.assertFalse(fallback["weighted"])
        self.assertIsNone(fallback["duration_balance"])

    def test_required_artifact_failures_are_redacted(self):
        fixture = self.fixture()
        path = fixture.base / "PRIVATE.json"
        args = (
            "verify-plan",
            "--plan",
            path,
            "--reference",
            "PRIVATE",
            "--shard",
            "PRIVATE",
        )
        self.assertEqual(self.invoke(fixture, *args, code=1)["artifacts"]["load"], "missing")
        for data in (
            b"{PRIVATE",
            b"[]",
            b"null",
            b"\xff",
            b'{"a":1,"a":2}',
            b'{"a":NaN}',
        ):
            with self.subTest(data=data):
                path.write_bytes(data)
                report = self.invoke(fixture, *args, code=1)
                self.assertEqual(report["artifacts"]["load"], "invalid")
                self.assertEqual(report["status"], "REJECTED")
        path.unlink()
        path.symlink_to(fixture.source / "pytest.ini")
        self.assertEqual(self.invoke(fixture, *args, code=1)["artifacts"]["load"], "invalid")

    def test_counts_require_a_valid_plan_and_exact_coverage(self):
        fixture = self.fixture()
        reference, directories = fixture.bundle()
        path = fixture.base / "PRIVATE.json"
        path.write_text(json.dumps(fixture.plan))
        args = (
            "--plan",
            path,
            "--reference",
            reference,
            *(arg for directory in reversed(directories) for arg in ("--shard", directory)),
        )
        for command in ("aggregate", "verify-plan"):
            report = self.invoke(fixture, command, *args)
            self.assertEqual(
                report["shard_counts"],
                {"ordinary-000": 3, "ordinary-001": 2, "serial": 1},
            )
            self.assertEqual(report["collected_count"], 6)
            self.assertEqual(report["imbalance_ratio"], 1.5)
        value = json.loads(path.read_text())
        value.pop("plan_sha256")
        value["assignments"][1]["id"] = "ordinary-002"
        path.write_text(json.dumps(value | {"plan_sha256": sha(encoded(value))}))
        self.invoke(fixture, "aggregate", *args, code=1)
        path.write_text(json.dumps(fixture.plan))
        selection = directories[0] / "selection.json"
        selection.write_text("PRIVATE")
        self.assertIsNone(self.invoke(fixture, "aggregate", *args, code=1)["collected_count"])
        selection.unlink()
        self.invoke(fixture, "verify-plan", *args, code=1)

    def test_zero_based_bounds_and_empty_union(self):
        for roles in (
            [],
            ["serial"],
            ["ordinary-001"],
            ["ordinary-000", "ordinary-002"],
            ["ordinary-000"] * 2,
            ["ordinary--01"],
            ["ordinary-0000"],
        ):
            with self.subTest(roles=roles), self.assertRaises(ValueError):
                require_shard_indices([{"id": role} for role in roles])
        for total in (False, True, -1, 0, 1.5):
            with (
                self.subTest(total=total),
                self.assertRaisesRegex(ValueError, "invalid shard capacity"),
            ):
                expand({}, None, None, "ubuntu-24.04", 1, total)
        with self.assertRaisesRegex(ValueError, "empty reference collection"):
            require_reference_join([{"nodeids": [], "collection_skips": {}}], [], {})

    def test_reference_batches_cover_sixteen_ordinary_shards_once(self):
        import re
        from scripts.pytest_shards.support import (
            REFERENCE_ORDINARY_BATCH, reference_batches, role_order)
        assignments = [
            {"id": f"ordinary-{index:03d}", "modules": [f"tests/test_{index}.py"]}
            for index in range(16)]
        assignments.append({"id": "serial", "modules": ["tests/test_serial.py"]})
        plan = {"assignments": assignments}
        batches = reference_batches(plan)
        self.assertEqual(REFERENCE_ORDINARY_BATCH, 8)
        self.assertEqual([role for role, _group in batches], [
            "reference-ordinary-000", "reference-ordinary-001", "reference-serial"])
        self.assertEqual([len(group) for _role, group in batches], [8, 8, 1])
        self.assertEqual(
            [item for _role, group in batches for item in group],
            [item["id"] for item in assignments])
        roles = role_order(plan)
        pattern = re.compile(
            r"reference(?:-(?:serial|ordinary-[0-9]{3}))?|native|serial|ordinary-[0-9]{3}")
        self.assertTrue(all(pattern.fullmatch(role) for role in roles))
        self.assertNotIn("reference", roles)
        self.assertEqual(len(roles), 21)

    def test_run_and_expand_keep_raw_evidence_out_of_diagnostics(self):
        fixture = workflow.OpsShardWorkflow()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        path = fixture.base / "PRIVATE.json"
        path.write_text(json.dumps(fixture.targets))
        weights = fixture.base / "PRIVATE-weights.json"
        args = (
            "expand",
            "--source",
            fixture.source,
            "--targets",
            path,
            "--board",
            fixture.board_sha,
            "--runner",
            "ubuntu-24.04",
            "--capacity",
            "4",
            "--shards",
            "4",
            "--weights",
            weights,
        )
        for data, state in (
            (None, "missing"),
            ("PRIVATE", "invalid"),
            ('{"tests/test_a.py":42}', "loaded"),
        ):
            if data is not None:
                weights.write_text(data)
            report = self.invoke(fixture, *args)
            self.assertEqual(report["config_overrides"], ["weights"])
            self.assertEqual(report["artifacts"]["weights"], state)
            self.assertEqual(report["weighted"], state == "loaded")
            if state == "loaded":
                self.assertEqual(report["duration_balance"]["shard_ms"],
                                 {f"ordinary-{i:03d}": 42 for i in range(4)})
                self.assertEqual(report["duration_balance"]["imbalance_ratio"], 1.0)
            else:
                self.assertIsNone(report["duration_balance"])
        path.write_text(json.dumps(fixture.admission))
        args = (
            "run",
            "--source",
            fixture.source,
            "--admission",
            path,
            "--board",
            fixture.board,
            "--site",
            fixture.fixture.site,
        )
        for role, filename in (
            ("reference", "joined.json"),
            ("serial", "summary.json"),
        ):
            output = fixture.base / role
            run = (*args, "--role", role, "--output", output)
            report = self.invoke(fixture, *run)
            self.assertTrue((output / filename).is_file())
            self.assertEqual(report["artifacts"]["save"], "saved")
            self.assertEqual(report["config_overrides"], ["site", "pytest_addopts"])
            self.assertGreater(report["collected_count"], 0)
            self.assertEqual(self.invoke(fixture, *run, code=1)["artifacts"]["save"], "incomplete")
        self.invoke(
            fixture,
            *args,
            "--role",
            "ordinary-004",
            "--output",
            fixture.base / "bad",
            code=1,
        )

        empty = next(
            assignment["id"]
            for assignment in fixture.admission["ops_plan"]["assignments"]
            if assignment["modules"] == ["tests/test_skip_module.py"]
        )
        report = self.invoke(fixture, *args, "--role", empty, "--output", fixture.base / empty)
        self.assertEqual(report["shard_counts"], {empty: 0})
        self.assertEqual(report["collected_count"], 0)
        self.assertIsNone(report["imbalance_ratio"])
        self.assertEqual(report["pytest_exit_code"], 5)
        from scripts.pytest_shards.support import reference_batches
        batches = dict(reference_batches(fixture.admission["ops_plan"]))
        batch_role = next(role for role, group in batches.items() if empty in group)
        report = self.invoke(
            fixture, *args, "--role", batch_role, "--output", fixture.base / "reference-batch")
        self.assertEqual(report["shard_counts"][empty], 0)
        self.assertEqual(set(report["shard_counts"]), set(batches[batch_role]))
        self.assertGreater(report["collected_count"], 0)

        # A signal is a negative subprocess result but must be a positive CLI exit.
        shell = fixture.base / "bash"
        shell.write_text(
            '#!/bin/sh\nif [ "$2" = --ci-selection ]; then\n'
            '  echo PRIVATE >&2\n  kill -TERM $$\nfi\nexec /bin/bash "$@"\n'
        )
        shell.chmod(0o755)
        fixture.env["PATH"] = str(fixture.base) + os.pathsep + fixture.env["PATH"]
        report = self.invoke(
            fixture,
            *args,
            "--role",
            "serial",
            "--output",
            fixture.base / "signal",
            code=143,
        )
        self.assertEqual(report["pytest_exit_code"], -15)
