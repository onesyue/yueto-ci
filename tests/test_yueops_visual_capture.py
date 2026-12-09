"""yueops Linux visual baselines are rendered by CI, never on a box (K50)."""
import unittest
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/yueops-visual-capture.yml"
TEXT = WORKFLOW.read_text(encoding="utf-8")
CODE = "\n".join(line for line in TEXT.splitlines() if not line.lstrip().startswith("#"))


class YueopsVisualCapture(unittest.TestCase):
    def test_capture_is_review_evidence_only(self):
        for forbidden in ("build-push-action", "imagetools create", "cosign", "promote", "packages: write",
                          "id-token: write", "contents: write", "pull_request"):
            self.assertNotIn(forbidden, CODE)
        self.assertTrue("permissions:\n  contents: read\n" in CODE)


    def test_exact_revision_is_required_and_checked_out_verbatim(self):
        data = yaml.safe_load(TEXT)
        trigger = data.get("on", data.get(True))
        inputs = trigger["workflow_dispatch"]["inputs"]
        self.assertIs(inputs["yueops_ref"]["required"], True)
        self.assertEqual(inputs["mode"]["options"], ["capture", "verify"])
        steps = data["jobs"]["capture"]["steps"]
        checkout = next(s for s in steps if s.get("with", {}).get("path") == "source")
        self.assertEqual(checkout["with"]["repository"], "onesyue/yueops")
        self.assertEqual(checkout["with"]["ref"], "${{ steps.source.outputs.revision }}")
        self.assertIs(checkout["with"]["persist-credentials"], False)
        self.assertTrue("[0-9a-f]{40}" in CODE)
        self.assertTrue('test "$(git rev-parse HEAD)" = "$EXPECTED_SOURCE"' in CODE)


    def test_installs_never_run_lifecycle_scripts(self):
        for line in CODE.splitlines():
            if "pnpm install" in line or "npm ci" in line:
                self.assertTrue("--ignore-scripts" in line, line)


    def test_capture_fails_closed_on_incomplete_or_stray_output(self):
        self.assertTrue("'--update-snapshots=changed'" in CODE)
        self.assertTrue("incomplete Linux capture" in CODE)
        self.assertTrue("Capture produced Linux screenshots outside the selected specs" in CODE)
        self.assertTrue("public-pages-local.spec.ts" in CODE and "miniapp-pages-local.spec.ts" in CODE)
