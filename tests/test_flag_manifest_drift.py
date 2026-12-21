"""Synthetic CLI checks for reviewed defaults and missing flag bindings."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import check_flag_manifest


class FlagDriftTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for folder in ("scripts", "policy", ".github/workflows"):
            (self.root / folder).mkdir(parents=True)
        self.cli = self.root / "scripts/check_flag_manifest.py"
        shutil.copyfile(check_flag_manifest.__file__, self.cli)
        self.manifest = self.root / "policy/flags.json"
        self.workflow = self.root / ".github/workflows/build.yaml"
        self.workflow.write_text("env:\n  FEATURE: 'off'\n")
        self.script = self.root / "scripts/gate.sh"
        self.env = {
            "name": "FEATURE",
            "kind": "switch",
            "default": "off",
            "workflows": ["build.yaml"],
        }
        self.shell = {
            "name": "PRIVATE_SKIP",
            "kind": "switch",
            "default": "0",
            "scripts": ["gate.sh"],
        }
        self.write(self.env)

    def write(self, *rows):
        self.manifest.write_text(json.dumps({"flags": rows}))

    def report(self, code, *args):
        result = subprocess.run(
            [sys.executable, self.cli, *(args or ("--json",))],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        for private in ("PRIVATE", "gate.sh", "build.yaml", str(self.root)):
            self.assertNotIn(private, result.stdout)
        return json.loads(result.stdout)

    def test_json_matches_redacted_diagnostics_and_rejects_extra_arguments(self):
        clean = self.report(0)
        self.assertEqual(clean, self.report(0, "--diagnostics-json"))
        self.assertEqual((clean["status"], clean["bindings"]), ("passed", 1))
        for arg in ("--diagnostics-json", "--json", "PRIVATE"):
            with self.subTest(arg=arg):
                self.assertEqual(
                    self.report(2, "--json", arg)["status"], "invalid_arguments"
                )

    def test_last_removed_script_row_cannot_hide_a_default_off_switch(self):
        self.script.write_text('# ${IGNORED:-0}\ntest "${PRIVATE_SKIP:-0}" != 1\n')
        self.assertEqual(
            check_flag_manifest.check(self.root),
            ["scripts/gate.sh: PRIVATE_SKIP has no manifest row"],
        )
        self.assertEqual(self.report(1)["counts"]["unreviewed"], 1)
        self.write(self.env, self.shell)
        self.assertEqual(self.report(0)["bindings"], 2)
        self.script.unlink()
        self.assertEqual(self.report(1)["counts"]["stale"], 1)

    def test_wrong_fallback_is_not_masked_by_another_correct_use(self):
        self.write(self.env, self.shell)
        self.script.write_text('echo "${PRIVATE_SKIP:-0}" "${PRIVATE_SKIP:-1}"\n')
        self.workflow.write_text(
            "env:\n  FEATURE: 'off'\njobs:\n  second:\n    env:\n      FEATURE: 'on'\n"
        )
        self.assertEqual(
            self.report(1)["counts"], {"mismatch": 2, "stale": 0, "unreviewed": 0}
        )

    def test_duplicate_keys_are_local_to_one_mapping(self):
        self.workflow.write_text("env:\n  FEATURE: off\n  'FEATURE': off\n")
        self.assertEqual(self.report(1)["status"], "duplicate")
        self.workflow.write_text("env:\n  FEATURE: off\n" * 2)
        self.assertEqual(self.report(1)["status"], "duplicate")
        self.workflow.write_text(
            "jobs:\n  job:\n    steps:\n" + "      - env:\n          FEATURE: off\n" * 2
        )
        self.assertEqual(self.report(0)["status"], "passed")

    def test_literal_shell_examples_are_not_switches(self):
        self.script.write_text(
            "echo '${PRIVATE_SKIP:-0}'\n"
            'echo "\\${PRIVATE_SKIP:-0}" # ${PRIVATE_SKIP:-0}\n'
        )
        self.assertEqual(self.report(0)["status"], "passed")
        self.script.write_text('echo "it\'s # ${PRIVATE_SKIP:-0}"\n')
        self.assertEqual(self.report(1)["counts"]["unreviewed"], 1)

    def test_duplicate_manifest_fields_and_overlapping_sources_are_rejected(self):
        self.manifest.write_text('{"flags":[{"name":"PRIVATE","name":"FEATURE"}]}')
        self.assertEqual(self.report(1)["status"], "duplicate")
        self.write(
            self.env,
            dict(self.env, default="on", workflows=["other.yml", "build.yaml"]),
        )
        self.assertEqual(self.report(1)["status"], "duplicate")
        self.write(dict(self.env, default=False))
        self.assertEqual(self.report(1)["status"], "invalid_manifest")

    def test_input_binding_remains_reviewable_after_its_manifest_row_is_removed(self):
        source = """\
on:
  workflow_dispatch:
    inputs:
      skip:
        type: boolean
        default: false
env:
  FEATURE: off
  PRIVATE_SKIP: ${{ inputs.skip && 'true' || 'false' }}
"""
        self.workflow.write_text(source)
        self.assertEqual(self.report(1)["counts"]["unreviewed"], 1)
        self.write(
            self.env, dict(self.env, name="PRIVATE_SKIP", input="skip", default="false")
        )
        self.assertEqual(self.report(0)["bindings"], 3)
        self.workflow.write_text(
            source.replace("default: false", "default: false\n        default: false")
        )
        self.assertEqual(self.report(1)["status"], "duplicate")
        self.workflow.write_text(source.replace("inputs.skip", "inputs.other"))
        self.assertEqual(self.report(1)["counts"]["mismatch"], 1)

    def test_workflow_shell_default_does_not_replace_missing_env(self):
        self.workflow.write_text(
            'steps:\n  - run: echo "${FEATURE:-off}" "${PRIVATE_SKIP:-false}"\n'
        )
        self.assertEqual(
            self.report(1)["counts"], {"mismatch": 0, "stale": 1, "unreviewed": 1}
        )


if __name__ == "__main__":
    unittest.main()
