"""Drive the action and artifact policy against workflow YAML, including flow syntax."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CHECK = Path(__file__).resolve().parents[1] / "scripts/check_workflow_pins.py"
SHA = "a" * 40
DOWNLOAD = f"Actions/download-artifact@{SHA}"


class WorkflowPinsTest(unittest.TestCase):
    def check(self, source, status=1):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private-path.yaml"
            if source is not None:
                path.write_text(source, encoding="utf-8")
            result = subprocess.run(
                [sys.executable, CHECK, "--json", path],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        self.assertEqual(result.returncode, status, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private", result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["ok"], status == 0)
        return report

    def test_quoted_flow_and_reusable_references_ignore_script_text(self):
        report = self.check(
            f"""
jobs:
  first:
    uses: "org/repo/.github/workflows/test.yaml@{SHA}"
  second:
    steps:
      - {{'uses': 'org/repo/subdir@{SHA}'}}
      - run: |
          uses: org/repo@private
      - uses: {DOWNLOAD}
        with: {{digest-mismatch: error}}
""",
            status=0,
        )
        self.assertEqual(
            report, {"ok": True, "checked": 3, "downloads": 1, "errors": []}
        )

    def test_job_and_step_must_each_be_pinned(self):
        for ref in (
            "main",
            "v1",
            SHA[:-1],
            SHA + "0",
            SHA + "@main",
            "g" * 40,
            "0" * 40,
            "${{ inputs.private }}",
        ):
            with self.subTest(ref=ref):
                report = self.check(f"""
jobs:
  private: {{uses: "org/repo/.github/workflows/build.yml@{ref}"}}
  other:
    steps:
      - {{USES: 'org/repo@{ref}'}}
      - uses: org/repo@{SHA}
""")
                self.assertEqual(
                    report["errors"],
                    [
                        {"workflow": 1, "job": 1, "code": "invalid_action_pin"},
                        {
                            "workflow": 1,
                            "job": 2,
                            "step": 1,
                            "code": "invalid_action_pin",
                        },
                    ],
                )

    def test_noncanonical_download_paths_are_rejected(self):
        for path in (".", "subdir/.."):
            ref = f"actions/download-artifact/{path}@{SHA}"
            report = self.check(f"jobs: {{one: {{steps: [{{uses: {ref}}}]}}}}")
            self.assertEqual(report["errors"][0]["code"], "invalid_action_pin")

    def test_only_one_download_loses_verification(self):
        for change in (
            "",
            "with: {digest-mismatch: warn}",
            "with: {digest-mismatch: '${{ inputs.private }}'}",
            "with: {digest-mismatch: error}\n        continue-on-error: true",
        ):
            with self.subTest(change=change):
                report = self.check(f"""
jobs:
  build:
    steps:
      - uses: {DOWNLOAD}
        with: {{digest-mismatch: error}}
      - uses: {DOWNLOAD}
        {change}
""")
                code = (
                    "download_failure_ignored"
                    if "continue" in change
                    else "digest_mismatch_must_fail"
                )
                self.assertEqual(report["downloads"], 2)
                self.assertEqual(
                    report["errors"],
                    [
                        {"workflow": 1, "job": 1, "step": 2, "code": code},
                    ],
                )

    def test_invalid_sources_fail_without_echoing_content(self):
        for source in (
            None,
            "private: [",
            "jobs: []",
            "jobs: {build: {steps: private}}",
            "jobs: {build: {steps: [{run: private}]}}",
            f"jobs: {{build: {{uses: private, uses: org/repo@{SHA}}}}}",
            f"jobs: {{build: {{uses: private, USES: org/repo@{SHA}}}}}",
        ):
            with self.subTest(source=source):
                self.assertTrue(self.check(source)["errors"])
