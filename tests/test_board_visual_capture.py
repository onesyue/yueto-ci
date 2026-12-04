"""Exercise the capture workflow against a miniature Board checkout."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/board-visual-capture.yml"


class BoardVisualCapture(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.workspace = Path(scratch.name).resolve()
        self.source = self.workspace / "source"
        self.specs = self.source / "test/e2e/specs"
        self.specs.mkdir(parents=True)
        self.runner = self.workspace / "runner"
        self.runner.mkdir()
        self.env = dict(os.environ, RUNNER_TEMP=str(self.runner), VISUAL_SPEC="",
                        GITHUB_OUTPUT=str(self.runner / "output"), EXPECTED_SOURCE="fixture",
                        GITHUB_SHA="policy", GITHUB_RUN_ID="1")
        self.steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["capture"]["steps"]
        subprocess.run(["git", "init", "-q"], cwd=self.source, check=True)

    def add(self, filename, source):
        path = self.specs / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        subprocess.run(["git", "add", "--", filename], cwd=self.specs, check=True)

    def discover(self, requested=""):
        self.env["VISUAL_SPEC"] = requested
        step = next(s for s in self.steps if s.get("id") == "visuals")
        self.assertEqual(step["shell"], "python")
        return subprocess.run([sys.executable, "-c", step["run"]],
                              cwd=self.workspace / step["working-directory"], env=self.env,
                              capture_output=True, text=True, timeout=10)

    def selected(self):
        return json.loads((self.runner / "board-visual-specs.json").read_text())

    def test_discovers_new_screenshot_specs_and_ignores_other_files(self):
        self.add("user-login.spec.ts", 'await expect(page).toHaveScreenshot("login.png")')
        self.add("nested/settings.spec.js", "await expect(page)\n  .toHaveScreenshot /* Linux */\n ()")
        self.add("plain.spec.ts", 'await expect(page).toHaveTitle(".toHaveScreenshot()")')
        self.add("commented.spec.ts", "// await expect(page).toHaveScreenshot()")
        self.add("helper.ts", "await expect(page).toHaveScreenshot()")
        result = self.discover()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.selected(), ["nested/settings.spec.js", "user-login.spec.ts"])
        self.assertEqual(result.stdout.splitlines()[1:], self.selected())

    def test_optional_name_must_match_a_discovered_spec(self):
        self.add("user-login.spec.ts", "await expect(page).toHaveScreenshot()")
        self.add("plain.spec.ts", "await expect(page).toBeVisible()")
        result = self.discover("user-login")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.selected(), ["user-login.spec.ts"])
        for name in ("plain", "user-.*", "../user-login"):
            with self.subTest(name=name):
                result = self.discover(name)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("exactly one discovered screenshot spec", result.stderr)

    def test_empty_discovery_stops_capture(self):
        self.add("plain.spec.ts", "await expect(page).toBeVisible()")
        result = self.discover()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No screenshot specs", result.stderr)
        self.assertFalse((self.runner / "board-visual-specs.json").exists())

    def render(self):
        # Run the actual capture step. Stand-ins exercise its Playwright file filters
        # and write a fresh snapshot only when the selected spec matches.
        commands = self.workspace / "bin"
        commands.mkdir()
        for name in ("git", "psql", "corepack", "node"):
            script = commands / name
            script.write_text("#!/bin/sh\nprintf '%s\\n' fixture\n")
            script.chmod(0o755)
        pnpm = commands / "pnpm"
        pnpm.write_text(f"#!{sys.executable}\n" + """
import re, sys
from pathlib import Path
if 'test' in sys.argv:
    first = sys.argv.index('--update-snapshots=changed') + 1
    filters = sys.argv[first:]
    assert filters
    root = Path('test/e2e/specs')
    import os
    if os.environ.get('PNPM_SAW'):
        shots = root / '__screenshots__'
        Path(os.environ['PNPM_SAW']).write_text(' '.join(sorted(
            str(p.relative_to(shots)) for p in shots.rglob('*-linux.png'))) if shots.exists() else '')
    for spec in root.rglob('*.spec.ts'):
        if any(re.search(pattern, str(spec.resolve())) for pattern in filters):
            output = root / '__screenshots__' / spec.relative_to(root)
            output.mkdir(parents=True, exist_ok=True)
            (output / 'view-linux.png').write_bytes(b'fresh')
""")
        pnpm.chmod(0o755)
        self.env["PATH"] = str(commands) + os.pathsep + self.env["PATH"]
        step = next(s for s in self.steps if "pnpm run build" in s.get("run", ""))
        return subprocess.run(["bash", "-c", step["run"]],
                              cwd=self.workspace / step["working-directory"], env=self.env,
                              capture_output=True, text=True, timeout=10)

    def test_receipt_covers_only_rendered_specs_including_nested_names(self):
        self.add("nested/login.v2.spec.ts", "await expect(page).toHaveScreenshot()")
        self.add("nested/loginXv2.spec.ts", "await expect(page).toBeVisible()")
        self.add("settings.spec.ts", "await expect(page).toHaveScreenshot()")
        result = self.discover()
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.render()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads((self.source / "visual-capture.json").read_text())
        self.assertEqual(receipt["specs"], self.selected())
        self.assertEqual(sorted(receipt["files"]), [
            "nested/login.v2.spec.ts/view-linux.png", "settings.spec.ts/view-linux.png",
        ])

    def test_unselected_baselines_stay_in_place_and_out_of_the_artifact(self):
        # The Board snapshot policy refuses to start with no committed Linux baseline;
        # capturing one new spec must leave the others where Playwright can see them.
        self.add("new.spec.ts", "await expect(page).toHaveScreenshot()")
        self.add("old.spec.ts", "await expect(page).toHaveScreenshot()")
        self.add("__screenshots__/old.spec.ts/view-linux.png", "committed")
        result = self.discover("new")
        self.assertEqual(result.returncode, 0, result.stderr)
        pnpm_saw = self.workspace / "pnpm-saw"
        self.env["PNPM_SAW"] = str(pnpm_saw)
        result = self.render()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(pnpm_saw.read_text().split(), ["old.spec.ts/view-linux.png"])
        receipt = json.loads((self.source / "visual-capture.json").read_text())
        self.assertEqual(sorted(receipt["files"]), ["new.spec.ts/view-linux.png"])
        self.assertFalse((self.specs / "__screenshots__/old.spec.ts/view-linux.png").exists())

    def test_stale_committed_view_cannot_satisfy_capture(self):
        self.add("new.spec.ts", "await expect(page).toHaveScreenshot()")
        self.add("__screenshots__/new.spec.ts/missing-linux.png", "old")
        result = self.discover()
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.render()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing-linux.png", result.stderr)
        self.assertFalse((self.source / "visual-capture.json").exists())
