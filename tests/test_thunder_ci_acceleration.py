"""Guard-safe CI burst & cache acceleration contracts for build.yml."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "build.yml"
CACHE_ACTION = "actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9"


def _step_by_name(steps: list[dict], name: str) -> dict:
    matches = [step for step in steps if step.get("name") == name]
    assert len(matches) == 1, (name, len(matches))
    return matches[0]


class ThunderCiAccelerationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = WORKFLOW.read_text(encoding="utf-8")
        cls.workflow = yaml.safe_load(cls.raw)
        cls.jobs = cls.workflow["jobs"]

    def test_full_history_checkouts_enable_blobless_only_where_safe(self) -> None:
        full_history: list[tuple[str, str, object]] = []
        for job_name, job in self.jobs.items():
            for step in job.get("steps", []):
                uses = step.get("uses", "")
                with_cfg = step.get("with", {})
                if uses.startswith("actions/checkout@") and with_cfg.get("fetch-depth") == 0:
                    full_history.append(
                        (job_name, step.get("name", ""), with_cfg.get("filter"))
                    )

        expected = [
            # Historical control/skip/contract blobs are read after persist-credentials: false.
            ("plan", "Checkout exact Ops source for module planning", None),
            (
                "validate",
                "Checkout source repo",
                "${{ (matrix.validation == 'yue-node' || startsWith(matrix.validation, 'ui-')) && 'blob:none' || '' }}",
            ),
            ("validate", "Checkout the YueBoard commit named by the Node plan", "blob:none"),
            ("validate", "Checkout the YueBoard commit named by the signed Ops plan", None),
            (
                "validation-evidence",
                "Checkout exact Ops objects for independent evidence verification",
                None,
            ),
            ("build", "Checkout source repo", "blob:none"),
            ("ops-service-selection", "Checkout source repo", "blob:none"),
            ("publish", "Checkout source repo", "blob:none"),
            ("publish", "Checkout exact replacement evidence for resume", "blob:none"),
        ]
        self.assertEqual(full_history, expected)

    def test_blobless_local_git_clone_supports_input_fingerprint_at_head_and_historical_rev(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            origin = base / "origin"
            clone = base / "blobless"
            origin.mkdir()

            def git(cwd: Path, *args: str) -> str:
                return subprocess.check_output(
                    [
                        "git",
                        "-c",
                        "user.name=Fixture",
                        "-c",
                        "user.email=fixture@example.invalid",
                        "-c",
                        "commit.gpgsign=false",
                        "-c",
                        "uploadpack.allowFilter=true",
                        *args,
                    ],
                    cwd=cwd,
                    text=True,
                ).strip()

            git(origin, "init", "-q")
            (origin / "Dockerfile").write_text(
                "FROM scratch\nCOPY app/ /app/\n", encoding="utf-8"
            )
            (origin / ".dockerignore").write_text(".git\ndocs/\n", encoding="utf-8")
            (origin / "app").mkdir()
            (origin / "app" / "main.txt").write_text("v1\n", encoding="utf-8")
            (origin / "docs").mkdir()
            (origin / "docs" / "note.md").write_text("old-doc\n", encoding="utf-8")
            git(origin, "add", ".")
            git(origin, "commit", "-qm", "v1")
            first_rev = git(origin, "rev-parse", "HEAD")

            (origin / "docs" / "note.md").write_text("new-doc\n", encoding="utf-8")
            git(origin, "add", "docs/note.md")
            git(origin, "commit", "-qm", "doc-only update")
            head_rev = git(origin, "rev-parse", "HEAD")

            git(
                base,
                "clone",
                "--quiet",
                "--filter=blob:none",
                f"file://{origin}",
                str(clone),
            )
            # Simulate persist-credentials: false removing remote fetch access.
            git(clone, "remote", "set-url", "origin", "file:///nonexistent-origin")

            sys.path.insert(0, str(ROOT / "scripts"))
            try:
                from input_fingerprint.fingerprint import compare, compute
                from input_fingerprint.tree import LocalGit
            finally:
                sys.path.pop(0)

            local_git = LocalGit(clone)
            entry = {
                "service": "yue-node",
                "context": ".",
                "dockerfile": "Dockerfile",
            }
            at_first = compute(local_git, first_rev, entry)
            at_head = compute(local_git, head_rev, entry)
            self.assertNotIn("unknown", at_first)
            self.assertNotIn("unknown", at_head)
            self.assertEqual(compare(at_first, at_head), "unchanged")

    def test_ui_static_units_share_npm_and_pnpm_package_caches(self) -> None:
        steps = self.jobs["validate"]["steps"]
        npm_cache = _step_by_name(steps, "Restore npm cache (yueops frontends)")
        pnpm_cache = _step_by_name(steps, "Restore pnpm store (yueboard frontends)")

        for target in ("'yueops'", "'ui-console'", "'ui-miniapp'"):
            self.assertIn(f"matrix.validation == {target}", npm_cache["if"])
        self.assertIs(npm_cache.get("continue-on-error"), True)
        self.assertEqual(npm_cache["uses"], CACHE_ACTION)
        self.assertIn("yue-npm-v1-${{ runner.os }}-", npm_cache["with"]["restore-keys"])

        for target in ("'yueboard'", "'ui-board-web'", "'ui-site'"):
            self.assertIn(f"matrix.validation == {target}", pnpm_cache["if"])
        self.assertIs(pnpm_cache.get("continue-on-error"), True)
        self.assertEqual(pnpm_cache["uses"], CACHE_ACTION)
        self.assertIn("'site/pnpm-lock.yaml'", pnpm_cache["with"]["key"])
        self.assertIn("yue-pnpm-v1-${{ runner.os }}-", pnpm_cache["with"]["restore-keys"])

    def test_playwright_chromium_cache_covers_yueboard_frontend_shards(self) -> None:
        steps = self.jobs["validate"]["steps"]
        pw_cache = _step_by_name(steps, "Restore Playwright Chromium (yueboard frontends)")
        frontend_prepare = _step_by_name(steps, "Validate yueboard frontends")

        self.assertLess(steps.index(pw_cache), steps.index(frontend_prepare))
        self.assertIs(pw_cache.get("continue-on-error"), True)
        self.assertEqual(pw_cache["uses"], CACHE_ACTION)
        self.assertEqual(pw_cache["timeout-minutes"], 5)
        self.assertIn("matrix.validation == 'yueboard'", pw_cache["if"])
        for role in ("'frontends'", "'components'", "'e2e'"):
            self.assertIn(f"matrix.board_role == {role}", pw_cache["if"])
        self.assertIn("yue-local-release", pw_cache["if"])
        self.assertEqual(pw_cache["with"]["path"], "~/.cache/ms-playwright")
        self.assertEqual(
            pw_cache["with"]["key"],
            "${{ runner.os }}-${{ runner.arch }}-ms-playwright-${{ hashFiles('**/pnpm-lock.yaml') }}",
        )
        self.assertEqual(
            pw_cache["with"]["restore-keys"].strip(),
            "${{ runner.os }}-${{ runner.arch }}-ms-playwright-",
        )

    def test_raw_git_fetches_carry_low_speed_and_connect_timeout_guards(self) -> None:
        plan_fetch = _step_by_name(
            self.jobs["plan"]["steps"], "Fetch the default branch for admission"
        )["run"]
        evidence_fetch = _step_by_name(
            self.jobs["validation-evidence"]["steps"],
            "Fetch the default branch for evidence admission",
        )["run"]
        for script in (plan_fetch, evidence_fetch):
            self.assertIn("source scripts/ci-retry.sh", script)
            self.assertIn("ci_retry ", script)
            self.assertIn("-c http.connectTimeout=15", script)
            self.assertIn("-c http.lowSpeedLimit=1024", script)
            self.assertIn("-c http.lowSpeedTime=20", script)

        fork_verify = _step_by_name(
            self.jobs["validate"]["steps"], "Verify yue-node signed fork tags"
        )["run"]
        self.assertIn("source .ci-policy/scripts/ci-retry.sh", fork_verify)
        self.assertIn("ci_retry ", fork_verify)
        self.assertIn("GIT_CONFIG_COUNT=4", fork_verify)
        self.assertIn("GIT_CONFIG_KEY_1=http.connectTimeout", fork_verify)
        self.assertIn("GIT_CONFIG_VALUE_1=15", fork_verify)
        self.assertIn("GIT_CONFIG_KEY_2=http.lowSpeedLimit", fork_verify)
        self.assertIn("GIT_CONFIG_VALUE_2=1024", fork_verify)
        self.assertIn("GIT_CONFIG_KEY_3=http.lowSpeedTime", fork_verify)
        self.assertIn("GIT_CONFIG_VALUE_3=20", fork_verify)


if __name__ == "__main__":
    unittest.main()
