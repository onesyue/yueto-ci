import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "complexity-ratchet.py"
SPEC = importlib.util.spec_from_file_location("complexity_ratchet", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
ratchet = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = ratchet
SPEC.loader.exec_module(ratchet)


def function(ccn, nloc=10, fingerprint="original"):
    return ratchet.Function({"ccn": ccn, "nloc": nloc}, fingerprint)


class ComplexityRatchetTests(unittest.TestCase):
    def setUp(self):
        self.dead = {"go": 3, "python": 2}
        self.baseline = {
            "functions": {"legacy": function(40, 220).metrics},
            "dead_code": self.dead.copy(),
        }

    def test_new_function_over_either_limit_fails(self):
        for measured in (function(31), function(1, 201)):
            with self.subTest(measured=measured):
                self.assertEqual(
                    len(
                        ratchet.compare({"new": measured}, {}, self.dead, self.baseline)
                    ),
                    1,
                )
        self.assertEqual(
            ratchet.compare({"new": function(30, 200)}, {}, self.dead, self.baseline),
            [],
        )

    def test_changed_function_with_same_metrics_fails_and_untouched_passes(self):
        previous = {"existing": function(31)}
        self.assertEqual(
            ratchet.compare(previous, previous, self.dead, self.baseline), []
        )
        changed = {"existing": function(31, fingerprint="edited")}
        self.assertEqual(
            len(ratchet.compare(changed, previous, self.dead, self.baseline)), 1
        )

    def test_baselined_function_shrink_passes_and_reduces_budget(self):
        current = {"legacy": function(39, 210)}
        self.assertEqual(ratchet.compare(current, {}, self.dead, self.baseline), [])
        updated = ratchet.shrink(current, {"go": 2, "python": 1}, self.baseline)
        self.assertEqual(
            updated,
            {
                "functions": {"legacy": current["legacy"].metrics},
                "dead_code": {"go": 2, "python": 1},
            },
        )

    def test_baselined_function_growth_fails_even_when_other_metric_shrinks(self):
        for measured in (function(41, 200), function(39, 221)):
            with self.subTest(measured=measured):
                current = {"legacy": measured}
                self.assertEqual(
                    len(ratchet.compare(current, {}, self.dead, self.baseline)), 1
                )

    def test_dead_code_growth_fails_independently_for_each_language(self):
        for language in self.dead:
            with self.subTest(language=language):
                counts = self.dead | {language: self.dead[language] + 1}
                self.assertEqual(len(ratchet.compare({}, {}, counts, self.baseline)), 1)
                self.assertEqual(
                    ratchet.shrink({}, counts, self.baseline)["dead_code"], self.dead
                )

    def test_update_drops_resolved_entries_and_never_adds_or_expands_budgets(self):
        self.baseline["functions"]["deleted"] = function(50).metrics
        current = {"legacy": function(42, 215), "new": function(31)}
        self.assertEqual(
            ratchet.shrink(current, self.dead, self.baseline)["functions"],
            {"legacy": function(40, 215).metrics},
        )
        self.assertEqual(
            ratchet.shrink({"legacy": function(30, 200)}, self.dead, self.baseline)[
                "functions"
            ],
            {},
        )

    def test_invalid_baseline_is_a_scan_error(self):
        with self.assertRaises(ValueError):
            ratchet.validate_baseline('{"functions": {}, "dead_code": {"go": 0}}')

    def test_duplicate_budgets_and_falsey_scanner_objects_are_not_zero(self):
        for text in ('{"functions":{},"functions":{},"dead_code":{"go":0,"python":0}}',
                     '{"functions":{},"dead_code":{"go":0,"go":9,"python":0}}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                ratchet.validate_baseline(text)
        for text in ("{}", "false", "0", '""', '[{"Funcs":{}}]', '[{"Funcs":[null]}]',
                     '[{"Funcs":[{"Position":{"File":"a.go","Line":true,"Col":1}}]}]'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                list(ratchet.dead_positions(text))
        for text in ("null", "[]"):
            self.assertEqual(list(ratchet.dead_positions(text)), [])
        position = {"File": "a.go", "Line": 2, "Col": 3}
        output = json.dumps([{"Funcs": [{"Position": position}]}])
        self.assertEqual(list(ratchet.dead_positions(output)), [("a.go", 2, 3)])

    def test_offline_summary_measures_without_git_or_writing_baseline(self):
        def measurements(path, source):
            self.assertEqual(path, "sample.py")
            print(source, file=sys.stderr)
            return {"legacy": function(41, 221), "other": function(31)}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            baseline = root / ratchet.BASELINE
            baseline.parent.mkdir()
            original = json.dumps(self.baseline)
            baseline.write_text(original)
            source = root / "sample.py"
            source.write_text("fixture_private = 1")
            (root / "vendor").mkdir()
            (root / "vendor/ignored.py").write_bytes(b"\xff")
            for measured, dead, code, buckets in (
                (lambda *_: {}, self.dead, 0, {}),
                (measurements, {"go": 3, "python": 3}, 1,
                 {"ccn_growth": 1, "nloc_growth": 1, "over_limit": 1, "python_dead_code": 1}),
            ):
                stdout, stderr = StringIO(), StringIO()
                with (
                    patch.object(ratchet, "functions", measured),
                    patch.object(ratchet, "count_dead_code", return_value=dead),
                    patch.object(ratchet, "run", side_effect=AssertionError("unexpected subprocess")),
                    patch.object(sys, "argv", [str(SCRIPT), "--summary-json", tmp]),
                    patch.dict(os.environ),
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                ):
                    self.assertEqual(ratchet.main(), code)
                self.assertEqual(stderr.getvalue(), "")
                self.assertEqual(json.loads(stdout.getvalue()), {
                    "tool": "complexity-ratchet", "checked": 1, "buckets": buckets, "exit_code": code,
                })
                self.assertEqual(baseline.read_text(), original)

    def test_bad_encoding_and_malformed_baseline_are_input_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            baseline = root / ratchet.BASELINE
            baseline.parent.mkdir()
            (root / "sample.py").write_bytes(b"# coding: unknown-codec\n")
            for text in (json.dumps(self.baseline), '{"functions":'):
                baseline.write_text(text)
                result = subprocess.run([sys.executable, str(SCRIPT), tmp, "--summary-json"],
                                        text=True, capture_output=True, timeout=10, check=False)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stderr, "")
                self.assertEqual(json.loads(result.stdout), {
                    "tool": "complexity-ratchet", "checked": 0,
                    "buckets": {"input_error": 1}, "exit_code": 2,
                })
            for mode in ("--init-baseline", "--update-baseline"):
                result = subprocess.run([sys.executable, str(SCRIPT), tmp, "--summary-json", mode],
                                        capture_output=True, timeout=10, check=False)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(baseline.read_text(), '{"functions":')


if __name__ == "__main__":
    unittest.main()
