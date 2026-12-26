"""Exercise both handoff CLIs using local JSON and no GitHub credentials."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
DIGEST = "sha256:" + "a" * 64
ARTIFACT = {"name": "candidate-42-1-web", "expired": False}
RECEIPT = {
    "schema": 1,
    "service": "web",
    "repository": "onesyue/app",
    "source_sha": "b" * 40,
    "workflow_sha": "c" * 40,
    "run_id": "42",
    "run_attempt": "1",
    "image": "ghcr.io/onesyue/web",
    "digest": DIGEST,
}


def receipt(path, *args, operation="read", **extra):
    env = {
        "PATH": os.environ["PATH"],
        "CANDIDATE_SERVICE": "web",
        "CANDIDATE_REPOSITORY": "onesyue/app",
        "CANDIDATE_SOURCE_SHA": "b" * 40,
        "GITHUB_SHA": "c" * 40,
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "2",
        "CANDIDATE_BUILT_ATTEMPT": "1",
        **extra,
    }
    return subprocess.run(
        [sys.executable, SCRIPTS / "candidate-receipt.py", operation, path, *args],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def read_receipt(path, **extra):
    return receipt(path, **extra)


def select_artifact(path, *args):
    return subprocess.run(
        [
            sys.executable,
            SCRIPTS / "candidate-artifact.py",
            "select",
            "--run-id",
            "42",
            "--run-attempt",
            "2",
            "--family",
            "candidate",
            "--service",
            "web",
            "--artifacts",
            path,
            *args,
        ],
        text=True,
        capture_output=True,
        check=False,
    )


class CandidateValidationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)

    def assert_refused(self, result, prefix):
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.startswith(prefix), result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def diagnostic(self, result, *, code=0):
        self.assertEqual(result.returncode, code)
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        for private in ("private-fixture", ARTIFACT["name"], DIGEST, RECEIPT["source_sha"]):
            self.assertNotIn(private, result.stdout)
        data = json.loads(result.stdout)
        self.assertIs(data["ok"], code == 0)
        self.assertIs(type(data["checked"]), int)
        self.assertIsInstance(data["errors"], list)
        self.assertIs(bool(data["errors"]), code != 0)
        return data

    def test_candidate_receipt_requires_each_field(self):
        path = self.tmp_path / "receipt.json"
        for field in RECEIPT:
            with self.subTest(field=field):
                path.write_text(json.dumps({k: v for k, v in RECEIPT.items() if k != field}))
                self.assert_refused(read_receipt(path), "candidate receipt refused")

    def test_candidate_receipt_requires_exact_schema_and_identity(self):
        path = self.tmp_path / "receipt.json"
        for change in (
            {"schema": True},
            {"schema": 1.0},
            {"schema": 2},
            {"run_attempt": 1},
            {"run_id": 42},
            {"source_sha": "d" * 40},
            {"extra": "field"},
        ):
            with self.subTest(change=change):
                path.write_text(json.dumps(RECEIPT | change))
                self.assert_refused(read_receipt(path), "candidate receipt refused")

    def test_candidate_corrupt_or_ambiguous_receipt(self):
        path = self.tmp_path / "receipt.json"
        for raw in (
            b"{",
            b"\xff",
            b"[]",
            b'{"digest":"invalid",' + json.dumps(RECEIPT).encode()[1:],
        ):
            with self.subTest(raw=raw[:20]):
                path.write_bytes(raw)
                self.assert_refused(read_receipt(path), "candidate receipt refused")

    def test_candidate_pinned_digest_and_earlier_attempt(self):
        path = self.tmp_path / "receipt.json"
        path.write_text(json.dumps(RECEIPT))
        for extra in ({}, {"CANDIDATE_DIGEST": DIGEST}):
            result = read_receipt(path, **extra)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stderr, "")
            self.assertEqual(result.stdout, f"digest={DIGEST}\n")
        mismatch = read_receipt(path, CANDIDATE_DIGEST="sha256:" + "f" * 64)
        self.assert_refused(mismatch, "candidate receipt refused")
        self.assertNotIn(DIGEST, mismatch.stderr)

    def test_candidate_checksums_require_canonical_sha256(self):
        path = self.tmp_path / "data.json"
        for value in (
            None,
            1,
            DIGEST[:-1],
            DIGEST + "0",
            DIGEST.upper(),
            DIGEST + "\n",
            "sha512:" + "a" * 64,
        ):
            with self.subTest(value=value):
                path.write_text(json.dumps(RECEIPT | {"digest": value}))
                self.assert_refused(read_receipt(path), "candidate receipt refused")
                path.write_text(json.dumps([ARTIFACT | {"digest": value}]))
                self.assert_refused(select_artifact(path), "handoff artifact refused")

    def test_candidate_bad_entry_cannot_be_skipped_in_favor_of_valid_entry(self):
        path = self.tmp_path / "artifacts.json"
        for bad in (
            None,
            {},
            {"expired": False},
            {"name": ARTIFACT["name"]},
            ARTIFACT | {"expired": 0},
            ARTIFACT | {"expired": "false"},
            ARTIFACT | {"name": 42},
        ):
            with self.subTest(bad=bad):
                path.write_text(json.dumps([bad, ARTIFACT | {"name": "candidate-42-2-web"}]))
                self.assert_refused(select_artifact(path), "handoff artifact refused")

    def test_candidate_artifact_wrapper_and_duplicate_fields(self):
        path = self.tmp_path / "artifacts.json"
        payload = {"artifacts": [ARTIFACT | {"digest": DIGEST}]}
        path.write_text(json.dumps(payload))
        result = select_artifact(path)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout, "built_attempt=1\nname=candidate-42-1-web\n")
        path.write_text('{"artifacts":[],' + json.dumps(payload)[1:])
        self.assert_refused(select_artifact(path), "handoff artifact refused")

    def test_json_selects_earlier_attempt_and_omits_artifact_metadata(self):
        path = self.tmp_path / "artifacts.json"
        items = [{"name": "private-fixture", "expired": True}, ARTIFACT | {"digest": DIGEST}]
        path.write_text(json.dumps({"artifacts": items}))
        data = self.diagnostic(select_artifact(path, "--json"))
        self.assertEqual((data["built_attempt"], data["checked"]), ("1", 2))
        path.write_text(json.dumps([ARTIFACT, ARTIFACT]))
        self.assertIn("duplicate", self.diagnostic(select_artifact(path, "--json"), code=1)["errors"][0])

    def test_json_write_read_and_exclusive_creation(self):
        path = self.tmp_path / "private-fixture.json"
        write_env = {"GITHUB_RUN_ATTEMPT": "1", "CANDIDATE_DIGEST": DIGEST}
        written = self.diagnostic(receipt(path, "--json", operation="write", **write_env))
        self.assertEqual((written["operation"], written["checked"]), ("write", 1))
        self.assertEqual(json.loads(path.read_text()), RECEIPT)
        self.diagnostic(receipt(path, "--json", operation="write", **write_env), code=1)
        self.assertEqual(json.loads(path.read_text()), RECEIPT)
        self.assertEqual(self.diagnostic(receipt(path, "--json"))["operation"], "read")
        self.diagnostic(receipt(path, "--json", CANDIDATE_DIGEST="sha256:" + "d" * 64), code=1)
        self.diagnostic(receipt(path, "--json", CANDIDATE_SOURCE_SHA="private-fixture"), code=1)
        path.write_text(json.dumps({k: v for k, v in RECEIPT.items() if k != "service"}))
        self.assertIn("service", self.diagnostic(receipt(path, "--json"), code=1)["errors"][0])

    def test_json_rejection_excludes_paths_and_untrusted_input(self):
        for idx, run in enumerate((receipt, select_artifact)):
            for jdx, raw in enumerate(
                (None, b'{"private-fixture":', b"\xff", b'{"x":1,"x":2}', b"{}", b"[]", b'[{"name":"private-fixture"}]')
            ):
                with self.subTest(run=run.__name__, raw=raw):
                    path = self.tmp_path / f"private-fixture-{idx}-{jdx}.json"
                    if raw is not None:
                        path.write_bytes(raw)
                    data = self.diagnostic(run(path, "--json"), code=1)
                    self.assertEqual(data["checked"], 0)
                    self.assertFalse({"built_attempt", "digest", "name"} & data.keys())

    def test_json_missing_arguments(self):
        for script in ("candidate-artifact.py", "candidate-receipt.py"):
            with self.subTest(script=script):
                result = subprocess.run(
                    [sys.executable, SCRIPTS / script, "--json", "private-fixture"],
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(self.diagnostic(result, code=2)["checked"], 0)


if __name__ == "__main__":
    unittest.main()
