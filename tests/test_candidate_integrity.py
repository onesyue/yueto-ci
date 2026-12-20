"""Synthetic CLI checks for candidate files, live metadata and JSON diagnostics."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
RECEIPT = SCRIPTS / "candidate-receipt.py"
ARTIFACT = SCRIPTS / "candidate-artifact.py"
SELECT = (ARTIFACT, "select", "--family", "candidate", "--run-id", "42",
          "--run-attempt", "2", "--service", "web")
DIGEST = "sha256:" + "a" * 64
ENTRY = {"name": "candidate-42-2-web", "expired": False, "digest": DIGEST}
ENV = {
    "CANDIDATE_SERVICE": "web", "CANDIDATE_REPOSITORY": "onesyue/app",
    "CANDIDATE_SOURCE_SHA": "b" * 40, "GITHUB_SHA": "c" * 40,
    "GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "2", "CANDIDATE_DIGEST": DIGEST,
}


class CandidateIntegrityTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def cli(self, *args, **env):
        return subprocess.run(
            [sys.executable, *args], cwd=self.root, timeout=10, capture_output=True,
            text=True, check=False, env={"PATH": os.defpath, **ENV, **env},
        )

    def summary(self, *args, code=1, **env):
        result = self.cli(*args, "--json", **env)
        self.assertEqual(result.returncode, code, result)
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        for private in ("private", str(self.root), ENTRY["name"], DIGEST, ENV["GITHUB_SHA"]):
            self.assertNotIn(private, result.stdout)
        data = json.loads(result.stdout)
        self.assertIs(data["ok"], code == 0)
        self.assertIs(type(data["checked"]), int)
        self.assertIsInstance(data["errors"], list)
        self.assertEqual(bool(data["errors"]), code != 0)
        if code:
            self.assertEqual(data["checked"], 0)
            self.assertFalse({"built_attempt", "name", "digest"} & data.keys())
        return data

    def test_json_argument_errors_never_print_usage_or_echo_input(self):
        for args in ((ARTIFACT,), (RECEIPT,), (*SELECT, "--private"),
                     (RECEIPT, "read", "file", "private"), (RECEIPT, "--help"),
                     (ARTIFACT, "--help")):
            with self.subTest(args=args):
                self.summary(*args, code=2)
        for script in (ARTIFACT, RECEIPT):
            usage = self.cli(script)
            self.assertEqual(usage.returncode, 2)
            self.assertEqual(usage.stdout, "")
            self.assertIn("usage:", usage.stderr)

    def test_invalid_source_and_workflow_sha_never_create_receipts(self):
        for field in ("CANDIDATE_SOURCE_SHA", "GITHUB_SHA"):
            for value in ("a" * 39, "a" * 41, "Z" * 40, "A" * 40, "a" * 40 + "\n"):
                with self.subTest(field=field, value=value):
                    self.summary(RECEIPT, "write", "receipt.json", code=1, **{field: value})
                    self.assertFalse((self.root / "receipt.json").exists())

    def test_repository_rejects_dot_segments(self):
        for repo in ("onesyue/.", "onesyue/..", "onesyue/../private", r"onesyue/..\private"):
            with self.subTest(repo=repo):
                self.summary(RECEIPT, "write", "receipt.json", CANDIDATE_REPOSITORY=repo)
                self.assertFalse((self.root / "receipt.json").exists())

    def test_read_and_write_reject_parent_traversal_and_symlinks(self):
        (self.root / "sub").mkdir()
        (self.root / "alias").symlink_to("sub", target_is_directory=True)
        (self.root / "artifacts").write_text(json.dumps([ENTRY]))
        self.summary(RECEIPT, "write", "receipt", code=0)
        for name, args in (("artifacts", (*SELECT, "--artifacts")), ("receipt", (RECEIPT, "read"))):
            (self.root / "sub" / name).write_bytes((self.root / name).read_bytes())
            (self.root / f"link-{name}").symlink_to(name)
            for path in (f"sub/../{name}", f"alias/{name}", f"link-{name}"):
                with self.subTest(path=path):
                    self.summary(*args, path)
                    result = self.cli(*args, path)
                    self.assertEqual((result.returncode, result.stdout), (1, ""))
        for path in ("sub/../new", "alias/new", r"..\new"):
            with self.subTest(path=path):
                self.summary(RECEIPT, "write", path)
                self.assertFalse((self.root / path).exists())

    def test_non_regular_inputs_do_not_block(self):
        os.mkfifo(self.root / "private")
        self.summary(*SELECT, "--artifacts", "private")
        self.summary(RECEIPT, "read", "private")

    def test_unsafe_artifact_names_cannot_fall_back_to_valid_entry(self):
        for name in ("..", "../private", r"dir\private", "private\0", "/private",
                     "candidate-42-02-web", "candidate-42-invalid-web"):
            with self.subTest(name=name):
                (self.root / "list").write_text(json.dumps([ENTRY, {**ENTRY, "name": name}]))
                self.summary(*SELECT, "--artifacts", "list")

    def test_matching_workflow_identity_requires_run_id_and_canonical_sha(self):
        for workflow in (None, {}, {"id": 42}, {"head_sha": "a" * 40},
                         {"id": 43, "head_sha": "a" * 40}, {"id": 42, "head_sha": 1},
                         {"id": 42, "head_sha": "a" * 39}, {"id": 42, "head_sha": "A" * 40}):
            with self.subTest(workflow=workflow):
                item = {**ENTRY, "workflow_run": workflow}
                (self.root / "list").write_text(json.dumps([item]))
                self.summary(*SELECT, "--artifacts", "list")

    def test_live_list_requires_digest_and_binds_workflow_when_present(self):
        gh = self.root / "gh"
        gh.write_text('#!/bin/sh\nprintf "%s\\n" "$PAGES"\n')
        gh.chmod(0o700)
        workflow = {"id": 42, "head_sha": ENV["GITHUB_SHA"]}
        item = {**ENTRY, "workflow_run": workflow}
        for bad in ({"name": ENTRY["name"], "expired": False},
                    {**item, "digest": "sha256:" + "z" * 64},
                    {**item, "workflow_run": {**workflow, "head_sha": "d" * 40}}):
            with self.subTest(bad=bad):
                self.summary(*SELECT, PATH=str(self.root), PAGES=json.dumps([bad]))
        pages = json.dumps([{"name": "notes", "expired": False}]) + "\n" + json.dumps([item])
        data = self.summary(*SELECT, code=0, PATH=str(self.root), PAGES=pages)
        self.assertEqual((data["checked"], data["built_attempt"]), (2, "2"))

    def test_offline_list_keeps_optional_digest_and_distinguishes_service_suffix(self):
        items = [{"name": "candidate-42-1-web", "expired": False},
                 {"name": "candidate-42-2-admin-web", "expired": False}]
        (self.root / "list").write_text(json.dumps(items))
        result = self.cli(*SELECT, "--artifacts", "list")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout, "built_attempt=1\nname=candidate-42-1-web\n")


if __name__ == "__main__":
    unittest.main()
