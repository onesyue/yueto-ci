"""Offline contracts for duration estimates, suggestions and the balance CLI."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

import test_pytest_shards as fixtures

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.pytest_shards.balance import balance_report
from scripts.pytest_shards.support import encoded, sha


class ShardBalance(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.ShardPrimitives()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.root = fixture.base
        self.cli = fixture.policy / "scripts/pytest-shards.py"
        self.plan = fixture.plan
        self.path = self.root / "plan.json"
        self.path.write_bytes(encoded(self.plan))
        self.weights = self.root / "weights.json"
        first, second, self.serial = self.plan["assignments"]
        self.a, self.b = first["modules"]
        (self.c,) = second["modules"]
        self.history = {self.a: 9000, self.b: 7000, self.c: 2000}
        self.weights.write_text(json.dumps(self.history))

    def invoke(self, *args, code=0):
        result = subprocess.run(
            [sys.executable, self.cli, "balance", "--plan", self.path, *args, "--json"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertNotIn(str(self.root), result.stdout)
        self.assertNotIn("fixture-image", result.stdout)
        report = json.loads(result.stdout)
        self.assertFalse(report["release_acceptance"])
        return report

    def test_skew_and_deterministic_suggestion_preserve_the_plan_and_serial_role(self):
        report = self.invoke("--weights", self.weights)
        current, suggested = report["current"], report["suggested"]
        self.assertEqual(report["status"], "OK")
        self.assertEqual(
            current["shard_ms"], {"ordinary-000": 16000, "ordinary-001": 2000}
        )
        self.assertAlmostEqual(current["imbalance_ratio"], 16 / 9)
        self.assertTrue(current["imbalanced"])
        self.assertEqual(current["overloaded_shards"], ["ordinary-000"])
        self.assertEqual(suggested["max_ms"], 9000)
        self.assertEqual(suggested["imbalance_ratio"], 1)
        self.assertFalse(suggested["imbalanced"])
        self.assertEqual(
            suggested["assignments"],
            [
                {"id": "ordinary-000", "modules": [self.a]},
                {"id": "ordinary-001", "modules": sorted([self.b, self.c])},
                self.serial,
            ],
        )
        self.weights.write_text(json.dumps(dict(reversed(self.history.items()))))
        self.assertEqual(self.invoke("--weights", self.weights), report)
        self.assertEqual(self.path.read_bytes(), encoded(self.plan))

    def test_events_sum_phases_and_ignore_other_modules_and_serial(self):
        rows = [
            {
                "event": "phase_timing",
                "report_kind": "case",
                "duration_status": "measured",
                "duration_seconds": seconds,
                "nodeid": module + "::test_case",
            }
            for module, seconds in (
                (self.a, 4),
                (self.a, 5),
                (self.b, 7),
                (self.c, 2),
                (self.serial["modules"][0], 200),
                ("tests/test_old.py", 100),
            )
        ]
        events = self.root / "events.jsonl"
        events.write_text("bad row\n" + "\n".join(map(json.dumps, rows)))
        expected = self.invoke("--weights", self.weights)
        self.assertEqual(self.invoke("--timing", events), expected)
        self.assertEqual(self.invoke("--timing", self.root), expected)

    def test_missing_measurements_use_lower_median_and_threshold_is_strict(self):
        weights = {self.a: 6, self.b: False, self.c: 2}
        report = balance_report(self.plan, weights, 1.6)
        self.assertEqual(
            (report["measured_modules"], report["ordinary_modules"]), (2, 3)
        )
        self.assertEqual(report["current"]["max_ms"], 8)
        self.assertFalse(report["current"]["imbalanced"])
        self.assertTrue(
            balance_report(self.plan, weights, 1.5)["current"]["imbalanced"]
        )
        self.assertEqual(report["suggested"]["max_ms"], 6)

    def test_no_timing_does_not_claim_balance(self):
        self.weights.write_text(json.dumps({self.a: -1, self.b: 0, self.c: 1.5}))
        report = self.invoke("--weights", self.weights)
        self.assertEqual(report["status"], "NO_TIMING")
        self.assertEqual(report["measured_modules"], 0)
        self.assertIsNone(report["current"])
        self.assertIsNone(report["suggested"])

    def test_no_churn_when_greedy_would_make_a_balanced_plan_worse(self):
        # Greedy places 3,3,2,2,2 into loads 7 and 5. The existing 6/6 wins.
        first, second, _ = self.plan["assignments"]
        extra = ["tests/test_d.py", "tests/test_e.py"]
        second["modules"].extend(extra)
        self.plan["modules"].update(dict.fromkeys(extra, sha(b"")))
        self.plan.pop("plan_sha256")
        self.plan["plan_sha256"] = sha(encoded(self.plan))
        weights = dict.fromkeys(first["modules"], 3) | dict.fromkeys(
            second["modules"], 2
        )
        report = balance_report(self.plan, weights, 1)
        self.assertEqual(report["suggested"]["max_ms"], 6)
        self.assertEqual(report["suggested"]["assignments"], self.plan["assignments"])

    def test_bad_inputs_are_rejected_without_echoing_paths_or_contents(self):
        for flag, value in (
            ("--weights", self.root / "missing"),
            ("--timing", self.root),
        ):
            self.assertEqual(self.invoke(flag, value, code=1)["status"], "REJECTED")
        for value in ("0.9", "nan", "inf"):
            report = self.invoke("--weights", self.weights, "--max-skew", value, code=1)
            self.assertEqual(report["status"], "REJECTED")
        self.assertEqual(self.invoke(code=2)["status"], "INVALID_ARGUMENTS")
        self.plan["assignments"][0]["modules"].pop()
        self.path.write_bytes(encoded(self.plan))
        self.assertEqual(
            self.invoke("--weights", self.weights, code=1)["status"], "REJECTED"
        )
