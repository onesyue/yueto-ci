"""Exercise the actual W12 immutable handoff and its workflow consumers."""

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from pytest_shards.support import workflow_identity

RECEIPT = ROOT / "scripts/candidate-receipt.py"
ARTIFACT = ROOT / "scripts/candidate-artifact.py"
WORKFLOW = ROOT / ".github/workflows/build.yml"


class CandidateReceiptTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "candidate.json"
        self.env = dict(os.environ, CANDIDATE_SERVICE="yue-node",
                        CANDIDATE_REPOSITORY="onesyue/yue-node",
                        CANDIDATE_SOURCE_SHA="a" * 40, GITHUB_SHA="b" * 40,
                        GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="2",
                        CANDIDATE_DIGEST="sha256:" + "c" * 64)

    def cli(self, operation, *args, env=None, path="candidate.json"):
        return subprocess.run([sys.executable, str(RECEIPT), operation, path, *args],
                              cwd=self.path.parent, env=env or self.env, text=True, check=False,
                              capture_output=True, timeout=10)

    def offline(self, *args):
        return subprocess.run(
            [sys.executable, str(ARTIFACT), "select", "--family", "candidate",
             "--run-id", "123", "--run-attempt", "4", "--service", "yue-node",
             "--receipt", "./candidate.json", "--json", *args],
            cwd=self.path.parent, env={"PATH": ""}, check=False, text=True, capture_output=True, timeout=10)

    def test_actual_producer_consumer_round_trip_and_no_overwrite(self):
        written = self.cli("write")
        self.assertEqual(written.returncode, 0, written.stderr)
        self.assertEqual(written.stdout, "")
        original = self.path.read_bytes()
        self.assertNotEqual(self.cli("write").returncode, 0)
        self.assertEqual(self.path.read_bytes(), original)
        result = self.cli("read")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "digest=" + self.env["CANDIDATE_DIGEST"] + "\n")

    def test_missing_malformed_and_cross_identity_receipts_emit_no_digest(self):
        self.assertNotEqual(self.cli("read").returncode, 0)
        self.assertEqual(self.cli("write").returncode, 0)
        valid = json.loads(self.path.read_text())
        mutations: dict[str, object] = {key: {**valid, key: value} for key, value in {
            "service": "yueboard", "repository": "onesyue/yueboard",
            "source_sha": "d" * 40, "workflow_sha": "e" * 40,
            "run_id": "124", "run_attempt": "1", "schema": 2,
            "image": "ghcr.io/other/yue-node", "digest": "latest",
            "extra": "unreviewed",
        }.items()}
        mutations["no digest"] = {k: v for k, v in valid.items() if k != "digest"}
        mutations["list"] = []
        for name, record in mutations.items():
            with self.subTest(name=name):
                self.path.write_text(json.dumps(record))
                result = self.cli("read")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    def test_corrupt_or_ambiguous_receipt_never_emits_a_summary(self):
        self.assertEqual(self.cli("write").returncode, 0)
        valid = json.loads(self.path.read_text())
        invalid = [b"{", b"\xff", b"[" * 2000, b'{"digest":"bad",' + self.path.read_bytes()[1:]]
        for field in ("source_sha", "workflow_sha"):
            invalid.append(json.dumps({k: v for k, v in valid.items() if k != field}).encode())
        for change in ({"schema": True}, {"schema": 1.0}, {"run_attempt": 2}):
            invalid.append(json.dumps({**valid, **change}).encode())
        for index, raw in enumerate(invalid):
            with self.subTest(index=index):
                self.path.write_bytes(raw)
                result = self.cli("read", "--json", env={**self.env, "CANDIDATE_BUILT_ATTEMPT": "2"})
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn("candidate receipt refused", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_offline_check_binds_receipt_to_the_selected_build_attempt(self):
        written = self.cli("write", "--json")
        self.assertEqual(written.returncode, 0, written.stderr)
        record = json.loads(self.path.read_text())
        self.assertEqual(json.loads(written.stdout), record)
        later = {**self.env, "GITHUB_RUN_ATTEMPT": "4", "CANDIDATE_BUILT_ATTEMPT": "2"}
        self.assertEqual(json.loads(self.cli("read", "--json", env=later).stdout), record)
        item = {"name": "candidate-123-2-yue-node", "expired": False,
                "workflow_run": {"id": 123, "head_sha": self.env["GITHUB_SHA"]},
                "digest": "sha256:" + "d" * 64}  # Archive, not image.
        listing = self.path.with_name("artifacts.json")
        listing.write_text(json.dumps({"artifacts": [item, {"name": "candidate-123-5-yue-node"}]}))
        result = self.offline("--artifacts", listing.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {**record, "built_attempt": "2", "name": item["name"]})

        for change in ({"run_id": "124"}, {"run_attempt": "1"}, {"digest": "bad"},
                       {"repository": "onesyue/.."}, {"repository": "onesyue/."},
                       {"service": "other", "image": "ghcr.io/onesyue/other"}):
            with self.subTest(change=change):
                self.path.write_text(json.dumps({**record, **change}))
                refused = self.offline("--artifacts", listing.name)
                self.assertEqual(refused.returncode, 1)
                self.assertEqual(refused.stdout, "")
        self.path.write_text(json.dumps(record))
        for items in ([item, {"name": "candidate-123-3-yue-node"}], [{**item, "expired": True}],
                      [{**item, "expired": "true"}], [{**item, "expired": 1}],
                      [{**item, "workflow_run": {"id": 123}}],
                      [{**item, "workflow_run": {"id": 124, "head_sha": self.env["GITHUB_SHA"]}}],
                      [{**item, "workflow_run": {"id": 123, "head_sha": "f" * 40}}]):
            with self.subTest(items=items):
                listing.write_text(json.dumps(items))
                refused = self.offline("--artifacts", listing.name)
                self.assertEqual(refused.returncode, 1)
                self.assertEqual(refused.stdout, "")
        missing = self.offline()
        self.assertEqual(missing.returncode, 2)
        self.assertIn("--artifacts", missing.stderr)

    def test_relative_handoff_paths_cannot_traverse_or_follow_links_outside(self):
        directory = self.path.parent
        (directory / "sub").mkdir()
        traversal = "sub/../candidate.json"
        self.assertEqual(self.cli("write", path=traversal).returncode, 1)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.cli("write").returncode, 0)
        (directory / "alias").symlink_to(self.path)
        target = directory / "sub"
        (target / self.path.name).write_bytes(self.path.read_bytes())
        (directory / "link").symlink_to(target, target_is_directory=True)
        with tempfile.TemporaryDirectory() as other:
            (Path(other) / "nested").mkdir()
            (Path(other) / "nested/candidate.json").write_bytes(self.path.read_bytes())
            (directory / "outside").symlink_to(other, target_is_directory=True)
            self.assertEqual(self.cli("read", path="outside/nested/candidate.json").returncode, 1)
        for path in (traversal, "alias", "link/candidate.json", str(directory / "link/candidate.json")):
            with self.subTest(path=path):
                refused = self.cli("read", path=path)
                self.assertEqual(refused.returncode, 1)
                self.assertEqual(refused.stdout, "")
        listing = directory / "artifacts.json"
        listing.write_text('[{"name":"candidate-123-2-yue-node"}]')
        refused = self.offline("--artifacts", "sub/../artifacts.json")
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(refused.stdout, "")

    def test_missing_identity_and_invalid_digest_cannot_create_receipt(self):
        for key in self.env.keys() & {
            "CANDIDATE_SERVICE", "CANDIDATE_REPOSITORY", "CANDIDATE_SOURCE_SHA",
            "GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "CANDIDATE_DIGEST",
        }:
            with self.subTest(key=key):
                env = {**self.env, key: ""}
                self.assertNotEqual(self.cli("write", env=env).returncode, 0)
                self.assertFalse(self.path.exists())


class FrozenPlanTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.calls = self.directory / "calls"
        curl = self.directory / "curl"
        curl.write_text('#!/bin/bash\nset -eu\nprintf "%s\\n" "${!#}" >> "$TEST_CALLS"\n'
                        '[ "${TEST_FAIL:-0}" = 0 ] || exit 22\n'
                        'printf \'%s\\n\' "$TEST_RESPONSE"\n')
        curl.chmod(0o755)
        self.env = dict(os.environ, PATH=str(self.directory) + os.pathsep + os.environ["PATH"],
                        GH_API_TOKEN="test-token", TEST_CALLS=str(self.calls),
                        TEST_RESPONSE=json.dumps({"sha": "a" * 40}))
        self.plan = {
            "matrix": [{"repo": "onesyue/yue-node", "ref": "feature/frozen", "service": "yue-node"},
                       {"repo": "onesyue/yueboard", "ref": "b" * 40, "service": "yueboard"}],
            "validation_matrix": [{"repo": "onesyue/yue-node", "ref": "feature/frozen", "validation": "node"},
                                  {"repo": "onesyue/yuelink", "ref": "master", "validation": "link"}],
            "has_builds": True,
        }

    def cli(self, plan=None, **env):
        return subprocess.run(["bash", str(ROOT / "scripts/freeze-build-plan.sh")],
                              input=json.dumps(self.plan if plan is None else plan),
                              env={**self.env, **env}, text=True, capture_output=True, timeout=10)

    def test_resolves_once_and_preserves_every_build_and_validation_obligation(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = copy.deepcopy(self.plan)
        expected["matrix"][0]["ref"] = "a" * 40
        for row in expected["validation_matrix"]:
            row["ref"] = "a" * 40
        self.assertEqual(json.loads(result.stdout), expected)
        self.assertEqual(self.calls.read_text().splitlines(), [
            "https://api.github.com/repos/onesyue/yue-node/commits/feature%2Ffrozen",
            "https://api.github.com/repos/onesyue/yuelink/commits/master",
        ])
        self.calls.unlink()
        repeated = self.cli(expected)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(json.loads(repeated.stdout), expected)
        self.assertFalse(self.calls.exists())

    def test_failed_lookup_or_invalid_identity_never_outputs_a_plan(self):
        for env in ({"TEST_FAIL": "1"}, {"TEST_RESPONSE": '{}'},
                    {"TEST_RESPONSE": '{"sha":"master"}'}, {"TEST_RESPONSE": '{'}):
            with self.subTest(env=env):
                result = self.cli(**env)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
        for field, value in (("repo", "other/repo"), ("ref", "")):
            plan = copy.deepcopy(self.plan)
            plan["matrix"][0][field] = value
            result = self.cli(plan)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")

    def test_source_only_plan_keeps_build_matrix_empty(self):
        plan = {"matrix": [], "validation_matrix": self.plan["validation_matrix"], "has_builds": False}
        result = self.cli(plan)
        self.assertEqual(result.returncode, 0, result.stderr)
        frozen = json.loads(result.stdout)
        self.assertEqual(frozen["matrix"], [])
        self.assertFalse(frozen["has_builds"])


class PublicationWiringTest(unittest.TestCase):
    def assert_handoff(self, workflow):
        build, publish = workflow.split("\n  build:\n", 1)[1].split("\n  publish:\n", 1)
        self.assertTrue(build.startswith("    needs: [plan]\n"))
        # Publication joins verified candidates with complete validation evidence.
        self.assertTrue(publish.startswith("    needs: [build, plan, validate, validation-evidence, ops-service-selection]\n"))
        self.assertIn("needs.plan.outputs.has_builds == 'true'", publish)
        self.assertIn('$services[$service] == true', publish)
        self.assertIn("needs.validation-evidence.outputs.services != ''", publish)
        self.assertNotIn("continue-on-error", build + publish)
        self.assertNotIn("built-${SOURCE_SHA}", build)
        self.assertNotIn('promotion_tag_args=', build)
        self.assertLess(build.index("Generate signed GitHub build provenance"),
                        build.index("Record verified candidate digest"))
        self.assertIn("CANDIDATE_DIGEST: ${{ steps.image_digest.outputs.digest }}", build)
        for job in (build, publish):
            self.assertIn("CANDIDATE_SOURCE_SHA: ${{ matrix.ref }}", job)
            self.assertIn('[ "$(git rev-parse HEAD)" = "$CANDIDATE_SOURCE_SHA" ]', job)
        self.assertIn("name: candidate-${{ github.run_id }}-${{ github.run_attempt }}-${{ matrix.service }}", build)
        self.assertIn("candidate-artifact.py select", publish)
        self.assertIn("--family candidate", publish)
        self.assertIn("name: ${{ steps.candidate_artifact.outputs.name }}", publish)
        self.assertIn("CANDIDATE_BUILT_ATTEMPT: ${{ steps.candidate_artifact.outputs.built_attempt }}", publish)
        self.assertIn("actions: read", publish)
        evidence = workflow.split("\n  validation-evidence:\n", 1)[1].split("\n  build:\n", 1)[0]
        self.assertIn("scripts/select-ops-shard-artifacts.py", evidence)
        self.assertIn("YUETO_HANDOFF_ATTEMPT: ${{ needs.plan.outputs.admission_attempt }}", evidence)
        self.assertIn("ops-admission-${{ github.run_id }}-${{ needs.plan.outputs.admission_attempt }}", evidence)
        self.assertIn("artifact-ids: ${{ steps.shard_artifacts.outputs.ids }}", evidence)
        self.assertIn("actions: read", evidence)
        self.assertIn("overwrite: false", build)
        self.assertIn("digest-mismatch: error", publish)
        self.assertIn('candidate-receipt.py read', publish)
        self.assertNotIn("CANDIDATE_TAG", publish)
        self.assertNotIn('imagetools inspect "$CANDIDATE_TAG"', publish)
        self.assertLess(publish.index("Resolve verified candidate digest"),
                        publish.index("Mark this source revision as built"))
        self.assertIn("DIGEST: ${{ steps.build.outputs.digest }}", publish)
        self.assertIn('bash scripts/freeze-build-plan.sh', workflow)
        self.assertLess(workflow.index('bash scripts/freeze-build-plan.sh'),
                        workflow.index('echo "matrix=$matrix"'))

    def test_actual_workflow_consumes_frozen_plan_and_candidate(self):
        self.assert_handoff(WORKFLOW.read_text())

    def test_mutations_cannot_bypass_join_or_immutable_handoff(self):
        workflow = WORKFLOW.read_text()
        for old, new in (
            ("    needs: [build, plan, validate, validation-evidence, ops-service-selection]\n", "    needs: [build, plan]\n"),
            ("    needs: [build, plan, validate, validation-evidence, ops-service-selection]\n", "    needs: [build, plan, validate]\n"),
            ("    needs: [build, plan, validate, validation-evidence, ops-service-selection]\n", "    needs: [plan, validate, validation-evidence]\n"),
            ("candidate-receipt.py read", "candidate-receipt.py write"),
            ("CANDIDATE_DIGEST: ${{ steps.image_digest.outputs.digest }}", "CANDIDATE_DIGEST: latest"),
            ("digest-mismatch: error", "digest-mismatch: warn"),
            ("bash scripts/freeze-build-plan.sh", "cat"),
            ("candidate-artifact.py select", "echo skipped"),
            ("steps.candidate_artifact.outputs.name", "candidate-${{ github.run_id }}-${{ github.run_attempt }}-${{ matrix.service }}"),
            ("needs.plan.outputs.admission_attempt", "github.run_attempt"),
        ):
            with self.subTest(old=old), self.assertRaises(AssertionError):
                self.assert_handoff(workflow.replace(old, new))


class LaterAttemptReceiptTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "candidate.json"
        self.env = dict(os.environ, CANDIDATE_SERVICE="yueops-web",
                        CANDIDATE_REPOSITORY="onesyue/yueops",
                        CANDIDATE_SOURCE_SHA="a" * 40, GITHUB_SHA="b" * 40,
                        GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="2",
                        CANDIDATE_DIGEST="sha256:" + "c" * 64)

    def cli(self, operation, env=None):
        return subprocess.run([sys.executable, str(RECEIPT), operation, str(self.path)],
                              env=env or self.env, text=True, capture_output=True, timeout=10)

    def test_later_attempt_reads_only_the_attempt_that_built_the_candidate(self):
        self.assertEqual(self.cli("write").returncode, 0)
        accepted = {
            "same": {**self.env, "CANDIDATE_BUILT_ATTEMPT": "2"},
            "later": {**self.env, "GITHUB_RUN_ATTEMPT": "4", "CANDIDATE_BUILT_ATTEMPT": "2"},
        }
        refused = {
            "wrong": {**self.env, "GITHUB_RUN_ATTEMPT": "4", "CANDIDATE_BUILT_ATTEMPT": "1"},
            "newer": {**self.env, "CANDIDATE_BUILT_ATTEMPT": "3"},
            "malformed": {**self.env, "CANDIDATE_BUILT_ATTEMPT": "0"},
            "unset": {**self.env, "GITHUB_RUN_ATTEMPT": "4"},
        }
        for name, env in accepted.items():
            with self.subTest(name=name):
                result = self.cli("read", env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "digest=" + self.env["CANDIDATE_DIGEST"] + "\n")
        for name, env in refused.items():
            with self.subTest(name=name):
                result = self.cli("read", env)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")


class CandidateArtifactTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)

    def cli(self, payload, *args):
        path = Path(self.temporary.name) / "artifacts.json"
        path.write_text(json.dumps(payload))
        return subprocess.run(
            [sys.executable, str(ARTIFACT), "select",
             "--artifacts", str(path), *args],
            check=False, text=True, capture_output=True, timeout=10)

    def test_resume_reads_the_attempt_that_stored_the_artifact(self):
        artifacts = [
            {"name": "candidate-9-1-yueops-web", "expired": False},
            {"name": "candidate-9-2-yueops-web", "expired": False},
            {"name": "candidate-9-1-yue-bot", "expired": False},
            {"name": "notes", "expired": False},
        ]
        current = self.cli(artifacts, "--family", "candidate", "--run-id", "9",
                           "--run-attempt", "2", "--service", "yueops-web")
        self.assertEqual(current.returncode, 0, current.stderr)
        self.assertEqual(current.stdout, "built_attempt=2\nname=candidate-9-2-yueops-web\n")
        earlier = self.cli(
            [item for item in artifacts if item["name"] != "candidate-9-2-yueops-web"],
            "--family", "candidate", "--run-id", "9", "--run-attempt", "3",
            "--service", "yueops-web")
        self.assertEqual(earlier.returncode, 0, earlier.stderr)
        self.assertEqual(earlier.stdout, "built_attempt=1\nname=candidate-9-1-yueops-web\n")
        admission = self.cli(
            [{"name": "ops-admission-9-1", "expired": False},
             {"name": "ops-admission-9-4", "expired": False}],
            "--family", "admission", "--run-id", "9", "--run-attempt", "2")
        self.assertEqual(admission.returncode, 0, admission.stderr)
        self.assertEqual(admission.stdout, "built_attempt=1\nname=ops-admission-9-1\n")
        summary = self.cli(artifacts, "--family", "candidate", "--run-id", "9", "--run-attempt", "2",
                           "--service", "yueops-web", "--json")
        self.assertEqual(json.loads(summary.stdout), {"built_attempt": "2", "name": "candidate-9-2-yueops-web"})

    def test_missing_expired_foreign_and_duplicate_artifacts_emit_no_name(self):
        cases = {
            "empty": [],
            "expired": [{"name": "candidate-9-1-yueops-web", "expired": True}],
            "other service": [{"name": "candidate-9-1-yue-bot", "expired": False}],
            "future": [{"name": "candidate-9-3-yueops-web", "expired": False}],
            "duplicate": [{"name": "candidate-9-1-yueops-web", "expired": False},
                          {"name": "candidate-9-1-yueops-web", "expired": False}],
            "broken": ["candidate-9-1-yueops-web"],
            "newline ignored": [{"name": "candidate-9-1-yueops-web\nextra", "expired": False}],
        }
        for name, payload in cases.items():
            with self.subTest(name=name):
                result = self.cli(payload, "--family", "candidate", "--run-id", "9",
                                  "--run-attempt", "2", "--service", "yueops-web")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(result.stdout, "")
                self.assertIn("handoff artifact refused", result.stderr)
        no_service = self.cli([], "--family", "candidate", "--run-id", "9", "--run-attempt", "2")
        self.assertNotEqual(no_service.returncode, 0)
        self.assertEqual(no_service.stdout, "")
        with_service = self.cli([], "--family", "admission", "--run-id", "9",
                                "--run-attempt", "2", "--service", "yueops-web")
        self.assertNotEqual(with_service.returncode, 0)
        self.assertEqual(with_service.stdout, "")


class HandoffAttemptIdentityTest(unittest.TestCase):
    def test_join_identity_uses_the_attempt_that_produced_the_admission(self):
        head = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
        keys = ("GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT",
                "GITHUB_REPOSITORY", "YUETO_HANDOFF_ATTEMPT")
        previous = {key: os.environ.get(key) for key in keys}
        os.environ["GITHUB_SHA"] = head
        os.environ["GITHUB_RUN_ID"] = "431"
        os.environ["GITHUB_RUN_ATTEMPT"] = "2"
        os.environ["GITHUB_REPOSITORY"] = "onesyue/yueto-ci"
        os.environ.pop("YUETO_HANDOFF_ATTEMPT", None)
        try:
            self.assertEqual(workflow_identity()["run_attempt"], "2")
            os.environ["YUETO_HANDOFF_ATTEMPT"] = "2"
            self.assertEqual(workflow_identity()["run_attempt"], "2")
            os.environ["YUETO_HANDOFF_ATTEMPT"] = "1"
            self.assertEqual(workflow_identity()["run_attempt"], "1")
            os.environ["YUETO_HANDOFF_ATTEMPT"] = "3"
            with self.assertRaisesRegex(ValueError, "newer"):
                workflow_identity()
            os.environ["YUETO_HANDOFF_ATTEMPT"] = "0"
            with self.assertRaisesRegex(ValueError, "invalid handoff"):
                workflow_identity()
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
