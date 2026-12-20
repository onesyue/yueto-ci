import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "complexity-ratchet.py"
SPEC = importlib.util.spec_from_file_location("complexity_ratchet", SCRIPT)
assert SPEC and SPEC.loader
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


class RatchetReportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name).resolve()
        self.baseline = {
            "functions": {"a::b.py::work()#2": {"ccn": 40, "nloc": 220}},
            "dead_code": {"go": 1, "python": 2},
        }
        self.measured = {
            "z.py": {
                "z.py::new()#1": ratchet.Function(
                    {"ccn": 1, "nloc": 203}, "new", "z.py", 5
                )
            },
            "a::b.py": {
                "a::b.py::work()#2": ratchet.Function(
                    {"ccn": 42, "nloc": 223}, "second", "a::b.py", 90
                ),
                "a::b.py::work()#1": ratchet.Function(
                    {"ccn": 31, "nloc": 20}, "edited", "a::b.py", 3
                ),
            },
        }
        self.previous = {"a::b.py::work()#1": function(31, 20)}
        self.dead = {"go": {}, "python": {"z.py": 2, "a::b.py": 1}}
        for path in self.measured:
            (self.repo / path).write_text("")

    def git(self, repo, command, operation, *args):
        self.assertEqual(command, "git")
        if operation == "rev-parse":
            return str(repo).encode() if args == ("--show-toplevel",) else b"revision"
        if operation == "ls-tree":
            return ratchet.BASELINE.encode()
        if operation == "show":
            self.assertEqual(args, (f"revision:{ratchet.BASELINE}",))
            return json.dumps(self.baseline).encode()
        if operation == "ls-files":
            return "\0".join(self.measured).encode()
        self.fail(operation)

    def invoke(self, *options):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, "argv", [str(SCRIPT), str(self.repo), *options]),
            patch.object(ratchet, "run", self.git),
            patch.object(
                ratchet, "functions", lambda path, source: self.measured[path]
            ),
            patch.object(ratchet, "previous_functions", return_value=self.previous),
            patch.object(ratchet, "dead_code_by_file", return_value=self.dead),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = ratchet.main()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_text_groups_by_path_then_line_and_shows_only_exceeded_metrics(self):
        code, out, err = self.invoke()
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(
            out.splitlines(),
            [
                "Scanned 2 files, 3 functions, dead code {'go': 0, 'python': 3}",
                "a::b.py:",
                "  L3 work()#1 (changed): ccn 31 > 30 (+1)",
                "  L90 work()#2 (budget growth): ccn 42 > 40 (+2)",
                "  L90 work()#2 (budget growth): nloc 223 > 220 (+3)",
                "z.py:",
                "  L5 new()#1 (new): nloc 203 > 200 (+3)",
                "python dead code: 3 > 2 (+1)",
                "  a::b.py: 1 current",
                "  z.py: 2 current",
            ],
        )

    def test_json_is_one_stable_document_with_numeric_deltas(self):
        code, out, err = self.invoke("--json")
        self.assertEqual((code, err), (1, ""))
        self.measured = dict(reversed(self.measured.items()))
        self.assertEqual(self.invoke("--json")[1], out)
        report = json.loads(out)
        self.assertEqual((report["status"], report["base"]), ("fail", "revision"))
        self.assertEqual(report["summary"]["dead_code"], {"go": 0, "python": 3})
        self.assertEqual(list(report["files"]), ["a::b.py", "z.py"])
        changed, ccn, nloc = report["files"]["a::b.py"]
        self.assertEqual(
            changed,
            {
                "line": 3,
                "function": "work()#1",
                "reason": "changed",
                "metric": "ccn",
                "limit": 30,
                "current": 31,
                "delta": 1,
            },
        )
        self.assertEqual((ccn["reason"], ccn["delta"]), ("budget_growth", 2))
        self.assertEqual((nloc["metric"], nloc["delta"]), ("nloc", 3))
        self.assertEqual(report["files"]["z.py"][0]["reason"], "new")
        self.assertEqual(
            report["dead_code"],
            {
                "python": {
                    "limit": 2,
                    "current": 3,
                    "delta": 1,
                    "by_file": self.dead["python"],
                }
            },
        )

    def test_moved_unchanged_function_and_equal_dead_code_counts_pass(self):
        self.measured = {
            "a::b.py": {
                "a::b.py::work()#1": ratchet.Function(
                    {"ccn": 31, "nloc": 20}, "original", "a::b.py", 100
                )
            }
        }
        self.dead = {"go": {"main.go": 1}, "python": {"a::b.py": 2}}
        code, out, err = self.invoke("--json")
        self.assertEqual((code, err), (0, ""))
        report = json.loads(out)
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["files"], {})
        self.assertEqual(report["dead_code"], {})

    def test_scan_error_is_distinct_from_regression_in_both_formats(self):
        del self.baseline["dead_code"]["go"]
        code, out, err = self.invoke("--json")
        self.assertEqual((code, err), (2, ""))
        report = json.loads(out)
        self.assertEqual(report["status"], "error")
        self.assertIn("expected baseline counters", report["error"])
        code, out, err = self.invoke()
        self.assertEqual((code, out), (2, ""))
        self.assertIn("Quality ratchet could not complete", err)

    def test_invalid_source_encoding_is_a_json_scan_error(self):
        (self.repo / "z.py").write_bytes(b"# coding: missing-codec\n")
        code, out, err = self.invoke("--json")
        self.assertEqual((code, err), (2, ""))
        self.assertEqual(json.loads(out)["status"], "error")

    def test_json_baseline_writes_keep_the_reviewed_schema(self):
        path = self.repo / ratchet.BASELINE
        code, out, _ = self.invoke("--init-baseline", "--json")
        self.assertEqual((code, json.loads(out)["status"]), (0, "initialized"))
        initial = ratchet.validate_baseline(path.read_bytes())
        self.assertEqual(self.invoke("--init-baseline", "--json")[0], 2)
        self.dead["go"] = {"main.go": 3}
        self.dead["python"] = {}
        code, out, _ = self.invoke("--update-baseline", "--json")
        self.assertEqual((code, json.loads(out)["status"]), (0, "updated"))
        updated = ratchet.validate_baseline(path.read_bytes())
        self.assertEqual(updated["functions"], initial["functions"])
        self.assertEqual(updated["dead_code"], {"go": 0, "python": 0})

    def test_dead_code_locations_count_distinct_tracked_go_and_python_findings(self):
        found = SimpleNamespace(filename=Path("nested/main.py"))
        scanner = Mock(exit_code=0)
        scanner.get_unused_code.return_value = [found, found]
        modules = {
            "vulture": SimpleNamespace(Vulture=lambda: scanner),
            "vulture.utils": SimpleNamespace(ExitCode=SimpleNamespace(NoDeadCode=0)),
        }
        hits = [
            {"Position": {"File": name, "Line": 1, "Col": col}}
            for name, col in (
                ("main.go", 1),
                ("main.go", 1),
                ("main.go", 2),
                ("other.go", 1),
            )
        ]
        sources = {"nested/main.go": "", "nested/main.py": ""}
        with (
            patch.dict(sys.modules, modules),
            patch.object(ratchet, "run", return_value=json.dumps([{"Funcs": hits}])),
        ):
            counts = ratchet.dead_code_by_file(self.repo, ["nested/go.mod"], sources)
        scanner.get_unused_code.assert_called_once_with(min_confidence=100)
        self.assertEqual(
            counts, {"go": {"nested/main.go": 2}, "python": {"nested/main.py": 2}}
        )


if __name__ == "__main__":
    unittest.main()
