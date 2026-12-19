"""Exercise the mirrored verdict at the exact receiver clock boundaries."""

import importlib.util
import json
import unittest
from pathlib import Path

CHECKER = (
    Path(__file__).resolve().parents[1]
    / "deadman/canonical/scripts/alert-chain-deadman-check.py"
)


class ReceiptEdgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("receipt_checker", CHECKER)
        if spec is None or spec.loader is None:
            raise RuntimeError("无法加载心跳检查器")
        cls.checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.checker)

    def verdict(self, raw):
        return self.checker.evaluate(raw, now=10000, max_age_seconds=2700)

    def test_past_and_future_limits_are_inclusive(self):
        for epoch, expected in (
            (7299.5, "stale"),
            (7300, "ok"),
            (12700, "ok"),
            (12700.5, "corrupt"),
        ):
            with self.subTest(epoch=epoch):
                verdict = self.verdict(json.dumps({"epoch": epoch, "status": "ok"}))
                self.assertEqual(verdict.state, expected)
                self.assertEqual(verdict.alarming, expected != "ok")

    def test_fresh_time_alone_never_suppresses_an_alarm(self):
        for payload, state in (
            (None, "corrupt"),
            ([], "corrupt"),
            ({"status": "ok"}, "corrupt"),
            ({"epoch": "10000", "status": "ok"}, "corrupt"),
            ({"epoch": 10000}, "degraded"),
            ({"epoch": 10000, "status": "unknown"}, "degraded"),
            ({"epoch": 7299, "status": "degraded"}, "stale"),
        ):
            with self.subTest(payload=payload):
                verdict = self.verdict(json.dumps(payload))
                self.assertEqual(verdict.state, state)
                self.assertTrue(verdict.alarming)
