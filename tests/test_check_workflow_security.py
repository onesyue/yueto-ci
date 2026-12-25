"""Unit and repository tests for static GitHub Actions workflow security gate."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / "scripts" / "check_workflow_security.py"
POLICY_ENTRY = ROOT / "scripts" / "check-policy.sh"
SHA = "a" * 40


class WorkflowSecurityGateTests(unittest.TestCase):
    def run_gate(self, workflow_source: str | None, *, expected_rc: int = 1) -> dict:
        with tempfile.TemporaryDirectory() as directory:
            wf_dir = Path(directory) / ".github" / "workflows"
            wf_dir.mkdir(parents=True)
            (wf_dir / "called.yml").write_text(
                "permissions:\n  contents: read\njobs:\n  inner:\n    runs-on: ubuntu-24.04\n"
                "    timeout-minutes: 5\n    steps:\n      - run: echo ok\n",
                encoding="utf-8",
            )
            target = wf_dir / "private-sample.yml"
            if workflow_source is not None:
                target.write_text(workflow_source, encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(CHECKER), "--json", str(target)],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        self.assertEqual(proc.returncode, expected_rc, proc.stderr + proc.stdout)
        self.assertEqual(proc.stderr, "")
        self.assertNotIn("private", proc.stdout)
        report = json.loads(proc.stdout)
        self.assertEqual(report["ok"], expected_rc == 0)
        return report

    def test_live_repository_workflows_pass_with_zero_violations(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(CHECKER), "--json"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["errors"], [])
        self.assertGreaterEqual(report["workflows"], 15)
        self.assertGreaterEqual(report["jobs"], 25)
        self.assertGreaterEqual(report["uses"], 100)

    def test_check_policy_ci_wires_workflow_security_gate(self) -> None:
        entry = POLICY_ENTRY.read_text(encoding="utf-8")
        self.assertIn("python3 scripts/check_workflow_security.py", entry)

    def test_valid_pinned_workflow_with_reusable_call_and_safe_env_passes(self) -> None:
        report = self.run_gate(
            f"""
name: Valid
on: pull_request
permissions:
  contents: read
jobs:
  local-call:
    uses: ./.github/workflows/called.yml
  external-call:
    uses: org/repo/.github/workflows/reusable.yml@{SHA}
  verify:
    runs-on: ubuntu-24.04
    timeout-minutes: 15
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@{SHA}
      - uses: docker://alpine@sha256:{"b" * 64}
      - name: Safe env binding for untrusted title and matrix expression
        env:
          PR_TITLE: ${{{{ github.event.pull_request.title }}}}
          HEAD_BRANCH: ${{{{ github.head_ref }}}}
        run: |
          printf '%s %s %s\\n' "$PR_TITLE" "$HEAD_BRANCH" "${{{{ github.run_id }}}}"
          echo "literal string '${{{{ 'github.head_ref' }}}}' is not context expansion"
""",
            expected_rc=0,
        )
        self.assertEqual(report["jobs"], 3)
        self.assertEqual(report["uses"], 4)

    def test_unpinned_external_and_docker_actions_fail_closed(self) -> None:
        for bad_uses in (
            "actions/checkout@v4",
            "actions/checkout@master",
            "actions/checkout@main",
            f"actions/checkout@{SHA[:-1]}",
            f"actions/checkout@{'A' * 40}",
            f"actions/checkout@{'0' * 40}",
            "actions/checkout@${{ inputs.ref }}",
            f"actions/checkout/../other@{SHA}",
            "docker://alpine:3.20",
            "./.github/actions/local-composite",
        ):
            with self.subTest(bad_uses=bad_uses):
                report = self.run_gate(
                    f"""
permissions:
  contents: read
jobs:
  build:
    runs-on: ubuntu-24.04
    timeout-minutes: 10
    steps:
      - uses: '{bad_uses}'
"""
                )
                self.assertEqual(
                    report["errors"],
                    [{"workflow": 1, "job": 1, "step": 1, "code": "unpinned_action"}],
                )

    def test_untrusted_github_expressions_inside_run_blocks_fail_closed(self) -> None:
        untrusted_expressions = (
            "${{ github.event.issue.title }}",
            "${{ github.event.issue.body }}",
            "${{ github.event.pull_request.title }}",
            "${{ github.event.pull_request.body }}",
            "${{ github.event.pull_request.head.ref }}",
            "${{ github['event'][\"pull_request\"]['title'] }}",
            "${{ github.event.comment.body }}",
            "${{ github.event.review.body }}",
            "${{ github.event.review_comment.body }}",
            "${{ github.event.discussion.title }}",
            "${{ github.event.commits[0].message }}",
            "${{ github.event.head_commit.message }}",
            "${{ github.head_ref }}",
            "${{ format('branch={0}', github.head_ref) }}",
        )
        for expr in untrusted_expressions:
            with self.subTest(expr=expr):
                report = self.run_gate(
                    f"""
permissions:
  contents: read
jobs:
  check:
    runs-on: ubuntu-24.04
    timeout-minutes: 10
    steps:
      - name: Unsafe shell interpolation
        run: |
          echo "{expr}"
"""
                )
                self.assertEqual(
                    report["errors"],
                    [{"workflow": 1, "job": 1, "step": 1, "code": "untrusted_run_expression"}],
                )

    def test_missing_or_broad_workflow_permissions_fail_closed(self) -> None:
        missing = self.run_gate(
            """
jobs:
  check:
    runs-on: ubuntu-24.04
    timeout-minutes: 10
    steps:
      - run: echo hi
"""
        )
        self.assertEqual(missing["errors"], [{"workflow": 1, "code": "missing_permissions"}])

        for bad_perm in ("write-all", "read-all", "contents: admin", "unknown-scope: read"):
            with self.subTest(bad_perm=bad_perm):
                perm_block = (
                    f"permissions: {bad_perm}"
                    if ":" not in bad_perm
                    else f"permissions:\n  {bad_perm}"
                )
                report = self.run_gate(
                    f"""
{perm_block}
jobs:
  check:
    runs-on: ubuntu-24.04
    timeout-minutes: 10
    steps:
      - run: echo hi
"""
                )
                self.assertEqual(
                    report["errors"], [{"workflow": 1, "code": "invalid_permissions"}]
                )

    def test_missing_or_invalid_job_timeout_minutes_fail_closed(self) -> None:
        no_timeout = self.run_gate(
            """
permissions:
  contents: read
jobs:
  check:
    runs-on: ubuntu-24.04
    steps:
      - run: echo hi
"""
        )
        self.assertEqual(
            no_timeout["errors"],
            [{"workflow": 1, "job": 1, "code": "missing_job_timeout"}],
        )

        for bad_timeout in ("0", "-10", "'15'", "361", "01", "${{ env.TIMEOUT }}"):
            with self.subTest(bad_timeout=bad_timeout):
                report = self.run_gate(
                    f"""
permissions:
  contents: read
jobs:
  check:
    runs-on: ubuntu-24.04
    timeout-minutes: {bad_timeout}
    steps:
      - run: echo hi
"""
                )
                self.assertEqual(
                    report["errors"],
                    [{"workflow": 1, "job": 1, "code": "invalid_job_timeout"}],
                )


if __name__ == "__main__":
    unittest.main()
