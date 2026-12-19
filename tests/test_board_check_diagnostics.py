"""Offline checks use synthetic files, never a checkout or running service."""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from scripts import board_check_diagnostics as diagnostics

HELPER = Path(__file__).resolve().parents[1] / "scripts/board_check_diagnostics.py"
MARKER = "private-marker"


class DiagnosticsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workflow = self.root / ".github/workflows/build.yml"
        self.workflow.parent.mkdir(parents=True)
        self.manifest = self.root / "policy/flags.json"
        self.manifest.parent.mkdir()
        (self.root / "scripts").mkdir()
        (self.root / ".node-version").write_text("24.1.0")
        self.rows = [{"kind": "switch", "name": "ENABLE_TEST", "default": "false",
                      "workflows": ["build.yml"]}]
        self.manifest.write_text(json.dumps({"flags": self.rows}))
        self.steps = [
            {"name": "Set up YueBoard Go", "with": {"go-version": "1.2.3"}, "uses": "setup-go"},
            {"name": "Set up Node", "with": {"node-version-file": ".ci-policy/.node-version"}, "uses": "setup-node"},
            {"name": "Set up Buf for YueBoard protocol compatibility", "uses": "setup-buf",
             "with": {"version": "1.2.3", "checksum": "a"*64}},
            *[{"name": name, "env": {"YUEBOARD_EXAMPLE": MARKER}, "run": "echo " + MARKER}
              for name in diagnostics.board.STEPS.values()],
            {"name": MARKER, "run": "pytest " + MARKER,
             "timeout-minutes": "${{ fromJSON(env.TEST_STEP_TIMEOUT_MINUTES) }}"},
        ]
        postgres = {"image": "mirror.gcr.io/library/postgres:18@sha256:" + "b"*64,
                    "env": {"POSTGRES_PASSWORD": "ci", "POSTGRES_DB": "yueboard_test"},
                    "options": '--health-cmd "pg_isready -U postgres" --health-interval 2s '
                               '--health-timeout 1s --health-retries 3'}
        self.env = {"ENABLE_TEST": "false", "TEST_STEP_TIMEOUT_MINUTES": "3"}
        self.job = {"services": {"postgres": postgres}, "steps": self.steps}
        self.write_workflow()
        self.execution = self.root / "execution.json"

    def write_workflow(self):
        self.workflow.write_text(yaml.safe_dump({"env": self.env, "jobs": {"validate": self.job}}))

    def cli(self, *argv):
        return subprocess.run([sys.executable, str(HELPER), "--root", str(self.root), *argv],
                              cwd=self.root, capture_output=True, text=True, timeout=10, check=False)

    def test_success_is_read_only_and_offline(self):
        def snapshot():
            return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

        (self.root / "scripts/ci_check_board_local.py").write_text("raise AssertionError")
        original = snapshot()
        with patch("subprocess.Popen", side_effect=AssertionError), patch("socket.socket", side_effect=AssertionError):
            self.assertEqual(diagnostics.summarize(self.root), {
                "checks": ["board", "timeouts", "flags"], "ok": True, "findings": [], "exit_code": 0})
        result = self.cli()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "看板离线检查通过。\n")
        self.assertEqual(result.stderr, "")
        self.assertEqual(snapshot(), original)

    def test_json_counts_sorted_causes_without_echoing_labels_or_values(self):
        del self.steps[-1]["timeout-minutes"]
        self.steps.append({"run": "go test " + MARKER})
        self.env["ENABLE_TEST"] = MARKER
        self.steps.pop(0)
        self.write_workflow()
        first = self.cli("--json")
        self.steps.reverse()
        self.write_workflow()
        second = self.cli("--json")
        self.assertEqual(first.stdout, second.stdout)
        self.assertEqual(first.returncode, 1)
        self.assertEqual(first.stderr, "")
        self.assertNotIn(MARKER, first.stdout)
        parsed = json.loads(first.stdout)
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["exit_code"], 1)
        self.assertEqual([(r["code"], r["count"]) for r in parsed["findings"]],
                         [("board_contract", 1), ("flag_default", 1), ("timeout_reference", 2)])
        plain = self.cli()
        self.assertEqual(plain.returncode, 1)
        self.assertIn("未引用命名的超时变量（2 项）", plain.stdout)
        self.assertNotIn(MARKER, plain.stdout + plain.stderr)

    def test_invalid_inputs_are_isolated_and_take_precedence(self):
        self.env["TEST_STEP_TIMEOUT_MINUTES"] = "0"
        self.write_workflow()
        self.manifest.write_text(MARKER)
        result = self.cli("--json")
        self.assertEqual(result.returncode, 2)
        self.assertEqual([row["code"] for row in json.loads(result.stdout)["findings"]],
                         ["flag_invalid", "timeout_minutes"])
        self.workflow.write_text("jobs: [" + MARKER)
        self.manifest.unlink()
        broken = self.cli("--json", "--execution", str(self.root / MARKER))
        self.assertEqual(broken.returncode, 2)
        self.assertEqual([r["code"] for r in json.loads(broken.stdout)["findings"]],
                         ["execution_invalid", "flag_invalid", "workflow_invalid"])
        self.assertNotIn(MARKER, broken.stdout + broken.stderr)
        invalid = self.cli("--" + MARKER)
        self.assertEqual(invalid.returncode, 2)
        self.assertNotIn(MARKER, invalid.stdout + invalid.stderr)

    def test_symlinks_are_not_followed(self):
        link = self.root / "scripts/sample.sh"
        link.symlink_to(self.workflow)
        self.assertEqual(diagnostics.summarize(self.root)["findings"][0]["code"], "flag_invalid")
        link.unlink()
        other = self.workflow.rename(self.root / "other")
        self.workflow.symlink_to(other)
        self.assertEqual(diagnostics.summarize(self.root)["exit_code"], 2)
        moved = self.workflow.parent.rename(self.root / "moved")
        self.workflow.parent.symlink_to(moved, target_is_directory=True)
        self.assertEqual(diagnostics.summarize(self.root)["exit_code"], 2)

    def test_role_outcomes_distinguish_failure_incomplete_and_corruption(self):
        roles = list(diagnostics.BOARD_ROLES)
        codes = dict.fromkeys(roles, 0)
        outcomes = {r: {"role": r, "exit_code": 0, "complete": True,
                        "source": "a"*40, "policy": "b"*40} for r in roles}
        receipt = {"roles": roles, "exit_codes": codes, "complete": True, "outcomes": outcomes}

        def assert_result(data, expected, causes):
            self.execution.write_text(json.dumps(data))
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                status = diagnostics.main(["--root", str(self.root), "--execution", str(self.execution), "--json"])
            self.assertEqual(status, expected)
            self.assertNotIn(MARKER, output.getvalue())
            self.assertEqual([r["code"] for r in json.loads(output.getvalue())["findings"]], causes)

        assert_result(receipt, 0, [])
        assert_result(receipt | {"failure_count": 1}, 1, ["execution_log"])
        assert_result(receipt | {"failure_count": False}, 2, ["execution_invalid"])
        assert_result({"roles": roles, "complete": False, "exit_codes": {}}, 2, ["execution_incomplete"])
        codes["race"] = outcomes["race"]["exit_code"] = 17
        assert_result(receipt, 1, ["execution_failed"])
        codes["quality"] = outcomes["quality"]["exit_code"] = 2
        assert_result(receipt, 2, ["execution_invalid"])
        outcomes["quality"].update(complete=False, infrastructure_errors=[MARKER])
        receipt["complete"] = False
        assert_result(receipt, 2, ["execution_failed", "execution_incomplete"])
        for changes in ({"roles": roles[:-1]}, {"outcomes": {}}, {"exit_codes": codes | {"race": True}}):
            assert_result(receipt | changes, 2, ["execution_invalid"])
        outcomes["race"]["policy"] = "d"*40
        assert_result(receipt, 2, ["execution_invalid"])


if __name__ == "__main__":
    unittest.main()
