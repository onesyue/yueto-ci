"""Exercise the read-only CLI on synthetic workflows under both pytest and unittest."""

import json
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/audit-workflow-hygiene.py"
SHA = "abc123de" * 5


class WorkflowHygieneTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = self.root / ".github/workflows"
        self.directory.mkdir(parents=True)

    def workflow(self, source, name="ci.yml"):
        path = self.directory / name
        path.write_text(textwrap.dedent(source), encoding="utf-8")
        return path

    def cli(self, *args, code=0):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def report(self, *args, code=0):
        result = self.cli("--json", *args, code=code)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertEqual(bool(report["errors"]), code == 2)
        return report

    def test_clean_workflow_uses_only_structural_keys_and_is_unchanged(self):
        path = self.workflow(f"""
            on: push
            jobs:
              build:
                runs-on: ubuntu-latest
                timeout-minutes: '120'
                steps:
                  - uses: ./local/action
                  - uses: 'vendor/repo/path@{SHA}' # v1
                  - uses: docker://registry/image@sha256:{"a" * 64}
                  - run: |
                      echo 'uses: vendor/fake@main'
                    timeout-minutes: 999
                    env:
                      uses: vendor/fake@v1
            """)
        before = path.read_bytes()
        self.workflow("invalid: [", "notes.txt")
        (self.directory / "nested").mkdir()
        self.workflow("invalid: [", "nested/ignore.yml")
        report = self.report()
        self.assertEqual(report["workflows"], 1)
        self.assertEqual(report["jobs"], 1)
        self.assertEqual(report["findings"], [])
        self.assertEqual(path.read_bytes(), before)

    def test_job_timeout_boundary_and_file_order(self):
        self.workflow("jobs: {slow: {timeout-minutes: 31}}", "z.yml")
        self.workflow("""
            jobs:
              fast: {timeout-minutes: 30}
              missing:
                steps:
                  - run: echo hi
                    timeout-minutes: 1
            """)
        report = self.report("--max-timeout-minutes", "30", code=1)
        self.assertEqual(report["max_timeout_minutes"], 30)
        self.assertEqual(report["jobs"], 3)
        self.assertEqual(
            report["findings"],
            [
                {"workflow": "ci.yml", "job": "missing", "rule": "missing-timeout"},
                {
                    "workflow": "z.yml",
                    "job": "slow",
                    "rule": "excessive-timeout",
                    "minutes": 31,
                },
            ],
        )

    def test_invalid_and_dynamic_timeouts_do_not_silently_pass(self):
        values = ["0", "-2", "01", "false", "null", "2.5", "${{ matrix.minutes }}"]
        self.workflow(
            "jobs:\n"
            + "".join(
                f"  job{i}:\n    timeout-minutes: {value}\n"
                for i, value in enumerate(values)
            )
        )
        findings = self.report(code=1)["findings"]
        self.assertEqual([item["value"] for item in findings], values)
        self.assertEqual({item["rule"] for item in findings}, {"invalid-timeout"})

    def test_remote_pins_are_checked_by_full_reference_and_step(self):
        refs = [
            "vendor/tool",
            "vendor/tool@",
            "vendor/tool@main",
            "vendor/tool@v1.2.3",
            "vendor/tool/sub@abc1234",
            "vendor/tool@" + "g" * 40,
            "vendor/tool@" + SHA + "1",
            "actions/checkout@v4",
            "docker://image:latest",
        ]
        self.workflow(
            "jobs:\n  lint:\n    timeout-minutes: 5\n    steps:\n"
            + "".join(f"      - uses: {ref}\n" for ref in refs)
        )
        findings = self.report(code=1)["findings"]
        self.assertEqual([item["uses"] for item in findings], refs)
        self.assertEqual(
            [item["step"] for item in findings], list(range(1, len(refs) + 1))
        )
        self.assertEqual({item["rule"] for item in findings}, {"floating-action"})

    def test_reusable_calls_only_check_the_remote_reference(self):
        ref = "vendor/lib/.github/workflows/reuse.yml"
        self.workflow(f"""
            jobs:
              local:
                uses: ./.github/workflows/shared.yml
              locked:
                uses: {ref}@{SHA}
              floating:
                uses: {ref}@main
            """)
        self.assertEqual(
            self.report(code=1)["findings"],
            [
                {
                    "workflow": "ci.yml",
                    "job": "floating",
                    "rule": "floating-action",
                    "uses": ref + "@main",
                },
            ],
        )

    def test_allowlist_round_trip_and_changed_budget_or_ref(self):
        source = """
            jobs:
              build:
                timeout-minutes: 150
                steps:
                  - uses: vendor/action@v1
              lint: {}
            """
        self.workflow(source)
        entries = self.report(code=1)["findings"]
        path = self.root / "allow.json"
        path.write_text(json.dumps(entries), encoding="utf-8")
        report = self.report("--allowlist", path)
        self.assertEqual(report["allowed"], entries)
        self.assertEqual(report["findings"], [])
        self.workflow(source.replace("150", "200").replace("@v1", "@main"))
        changed = self.report("--allowlist", path, code=1)
        self.assertEqual(changed["allowed"], [entries[2]])
        self.assertEqual(
            [f["rule"] for f in changed["findings"]],
            ["excessive-timeout", "floating-action"],
        )

    def test_exception_does_not_cover_another_step_job_or_file(self):
        source = """
            jobs:
              a: &job
                timeout-minutes: 5
                steps:
                  - uses: vendor/tool@main
                  - uses: vendor/tool@main
              b: *job
            """
        self.workflow(source)
        self.workflow(source, "second.yml")
        entry = {
            "workflow": "ci.yml",
            "job": "a",
            "rule": "floating-action",
            "step": 1,
            "uses": "vendor/tool@main",
        }
        path = self.root / "allow.json"
        path.write_text(json.dumps([entry]), encoding="utf-8")
        report = self.report("--allowlist", path, code=1)
        self.assertEqual(report["allowed"], [entry])
        self.assertEqual(len(report["findings"]), 7)

    def test_bad_allowlist_fails_closed(self):
        self.workflow("jobs: {build: {}}")
        path = self.root / "allow.json"
        for content in (
            "[",
            "{}",
            '["*"]',
            '[{"workflow":"ci.yml","job":"build","rule":"typo"}]',
            '[{"workflow":"ci.yml","job":"build","rule":"excessive-timeout","minutes":true}]',
            '[{"workflow":"ci.yml","job":"build","rule":"floating-action","uses":[]}]',
        ):
            with self.subTest(content=content):
                path.write_text(content, encoding="utf-8")
                report = self.report("--allowlist", path, code=2)
                self.assertEqual(report["allowed"], [])
                self.assertEqual(len(report["findings"]), 1)

    def test_malformed_input_keeps_other_files_and_never_prints_yaml(self):
        invalid = [
            "jobs: [PRIVATE_CONTENT",
            "jobs: {}",
            "jobs: []",
            "jobs: {bad: []}",
            "jobs: {a: {timeout-minutes: 5, timeout-minutes: 6}}",
            "jobs: {a: {steps: wrong}}",
            "jobs: {a: {steps: [wrong]}}",
            "jobs: {a: {steps: [{uses: []}]}}",
            "jobs: {a: {uses: vendor/workflow@main, steps: []}}",
            "jobs: {a: {uses: ./.github/workflows/b.yml, timeout-minutes: 999}}",
            "jobs: {a: {timeout-minutes: {note: PRIVATE_CONTENT}}}",
        ]
        for i, value in enumerate(invalid):
            self.workflow(value, f"bad{i}.yml")
        self.workflow("jobs: {good: {}}")
        report = self.report(code=2)
        self.assertEqual(len(report["errors"]), len(invalid))
        self.assertNotIn("PRIVATE_CONTENT", str(report))
        self.assertEqual(report["workflows"], 1)
        self.assertEqual(report["findings"][0]["job"], "good")

    def test_empty_directory_and_nonpositive_limit_are_errors(self):
        self.assertEqual(self.report(code=2)["workflows"], 0)
        self.assertIn("正整数", self.cli("--max-timeout-minutes", "0", code=2).stderr)
        report = self.report("--max-timeout-minutes", "bad", code=2)
        self.assertIn("正整数", report["errors"][0])

    def test_text_report_names_file_job_step_and_action(self):
        self.workflow("jobs: {build: {steps: [{uses: vendor/action@main}]}}")
        result = self.cli("--workflows-dir", self.directory, code=1)
        for detail in (
            "ci.yml",
            "build",
            "timeout-minutes",
            "第 1 步",
            "vendor/action@main",
        ):
            self.assertIn(detail, result.stdout)
