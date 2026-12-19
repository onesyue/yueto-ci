"""Synthetic evidence input guards. No live Git, signature or API calls."""

from __future__ import annotations

import datetime as dt
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / (name + ".py"))
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verification = load_script("verification-evidence")
source = load_script("source_evidence")

REVISION = "a" * 40
DIGEST = "b" * 64
MODULE = "tests/test_sample.py"
NODE = MODULE + "::test_example"


def skip_evidence():
    context = {"platform": "linux", "uid": 1}
    outcome = {"reason": "fixture", "when": "setup", "outcome": "skipped"}
    case = outcome | {"disposition": "SAME_RUN_NATIVE_REQUIRED", "module_blob": REVISION,
                      "native_target": MODULE}
    baseline = {"schema": 1, "status": "HISTORICAL_SKIPS_NOT_PASSES", "context": context,
                "inputs_sha256": DIGEST, "cases": {NODE: case}, "collection_skips": {}}
    bound = {"baseline": baseline, "source_revision": REVISION, "inputs_sha256": DIGEST,
             "evidence": {source.BASELINE: {"sha256": DIGEST}}}
    reference = {"assignment_id": "reference", "execution_context": context, "junit_sha256": DIGEST,
                 "collection_skips": {}, "nonpassing_outcomes": []}
    shard = reference | {"assignment_id": "ordinary-000", "nonpassing_outcomes": [outcome | {"nodeid": NODE}]}
    native = {"obligations": {MODULE: {"passed": [NODE]}}}
    return bound, {MODULE: REVISION}, {"reference": reference, "shards": [shard]}, native, {MODULE}


class SourceGuardsTest(unittest.TestCase):
    def test_bad_paths_never_fall_back_to_current_directory(self):
        with patch.object(source.subprocess, "run", side_effect=AssertionError):
            for path in ("", "  ", "a\0b"):
                with self.assertRaises(source.Rejected):
                    source.load(path, REVISION)
                with self.assertRaises(source.Rejected):
                    source.verify_signed_tree("unused", REVISION, policy_dir=path)
                with self.assertRaises(source.Rejected):
                    source.verify_commit(b"", policy_dir=path)
            with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(source.Rejected, "keyring"):
                source.verify_commit(b"", policy_dir=tmp)

    def test_reject_ambiguous_or_non_object_source_json(self):
        for raw in (b"null", b"[]", b"\xff", b'{"a":1,"a":2}', b'{"a":Infinity}', b"[" * 3000):
            with self.assertRaisesRegex(source.Rejected, "invalid evidence JSON"):
                source._json(raw)

    def test_keyring_rejects_boolean_schema_and_empty_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp)
            for schema, data in ((True, b"fixture"), (1, b"")):
                (policy / "yueops-owner.gpg").write_bytes(data)
                (policy / "yueops-owner-signers.json").write_text(json.dumps({
                    "schema": schema, "keyring_sha256": source.digest(data),
                }))
                with self.assertRaisesRegex(source.Rejected, "invalid trusted keyring"):
                    source.verify_commit(b"", policy)

    def test_missing_or_malformed_skip_records_are_controlled_rejections(self):
        bound, blobs, result, native, mandatory = skip_evidence()
        self.assertFalse(source.admit_skips(bound, blobs, result, native, mandatory)["skips_are_passes"])
        baseline = bound["baseline"]
        shard = result["shards"][0]
        for record, key, value in (
            (bound, "baseline", []), (bound, "evidence", {}), (bound, "source_revision", " "),
            (bound["evidence"][source.BASELINE], "sha256", "b" * 63),
            (baseline, "schema", True), (baseline, "inputs_sha256", "c" * 64),
            (baseline, "cases", []), (baseline, "collection_skips", []),
            (baseline["cases"][NODE], "reason", "  "), (result, "shards", None),
            (result, "reference", {}), (shard, "junit_sha256", "B" * 64),
            (shard, "assignment_id", "reference"), (shard, "assignment_id", " "),
            (shard, "execution_context", {"platform": "linux", "uid": True}),
            (shard, "nonpassing_outcomes", [{}]), (shard, "nonpassing_outcomes", [{"nodeid": []}]),
            (native, "obligations", []), (native["obligations"][MODULE], "passed", "prefix" + NODE),
        ):
            with self.subTest(key=key), patch.dict(record, {key: value}), self.assertRaises(source.Rejected):
                source.admit_skips(bound, blobs, result, native, mandatory)


class VerificationGuardsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "ops-admission.json"
        self.workflow = self.root / "workflow"
        self.workflow.write_bytes(b"fixture")
        self.context = {"run_id": "9", "run_attempt": "1", "policy_revision": REVISION}
        self.row = {"service": "yueboard", "validation": "yueboard", "ref": REVISION}
        self.admission = {"validation_matrix": [self.row], "admission_sha256": DIGEST,
                          "identity": self.context, "ops_plan": None}
        self.path.write_text(json.dumps(self.admission))
        self.env = {"RUNNER_TEMP": directory.name, "EVIDENCE_SELECTION": "[]", "EVIDENCE_SERVICE": "yueboard",
                    "EVIDENCE_BASE": "", "EVIDENCE_REF": REVISION, "GITHUB_REPOSITORY": "example/test",
                    "DEFAULT_BRANCH": "main", "GITHUB_RUN_ID": "9", "EVIDENCE_BUILDS": "[]"}

    def invoke(self, *args, **env):
        with patch.dict(os.environ, self.env | env, clear=True), patch.object(sys, "argv", ["script", *args]), \
                patch.object(verification, "WORKFLOW_PATH", str(self.workflow)), \
                patch.object(verification, "Api", side_effect=AssertionError), \
                patch("sys.stdout", new_callable=io.StringIO) as out, patch("sys.stderr", new_callable=io.StringIO) as err:
            status = verification.main()
        return status, out.getvalue(), err.getvalue()

    def test_identity_checks_fields_before_removing_run_bookkeeping(self):
        status, output, error = self.invoke("identity")
        self.assertEqual((status, error), (0, ""))
        self.assertRegex(output, r"^binding=[a-f0-9]{64}:[a-f0-9]{64}\n$")
        for changes in ({"identity": {}}, {"identity": self.context | {"run_attempt": " "}},
                        {"identity": self.context | {"policy_revision": None}},
                        {"admission_sha256": "A" * 64}, {"validation_matrix": [None]},
                        {"ops_plan": {"context": self.context, "plan_sha256": "", "assignments": []}}):
            self.path.write_text(json.dumps(self.admission | changes))
            self.assertEqual(self.invoke("identity")[:2], (1, ""))

    def test_no_lookup_or_binding_on_bad_local_input(self):
        self.assertEqual(self.invoke()[:2], (1, ""))
        self.assertEqual(self.invoke("decide", EVIDENCE_REF=""), (0, "Full validation required\n", ""))
        for changes in ({"RUNNER_TEMP": " "}, {"EVIDENCE_SELECTION": "[{}]"},
                        {"EVIDENCE_BUILDS": "null"}, {"EVIDENCE_SERVICE": "  "}):
            self.assertEqual(self.invoke("decide", **changes)[:2], (1, ""))
        for bad in (b"{", b"\xff", b"{}", b'{"x":"synthetic-invalid","x":1}'):
            self.path.write_bytes(bad)
            self.assertEqual(self.invoke("identity"), (1, "", "验证证据缺失、格式错误或无法读写\n"))

    def test_policy_comparison_rejects_ambiguous_paths(self):
        current, prior = {"head_sha": REVISION}, {"head_sha": "b" * 40}
        diff = {"status": "ahead", "behind_by": 0, "total_commits": 1, "commits": [{}]}
        for path in ("docs/", "docs/../scripts/target", "tests//x", "docs/ ", "tests/./x", "docs/a\\b"):
            self.assertFalse(verification.is_post_validation_path(path))
        renamed = {"filename": "tests/new.py", "status": "renamed"}
        for value in (None, [], diff | {"files": [renamed]}, diff | {"files": [None]},
                      diff | {"files": [{"filename": "tests/new.py"}]},
                      diff | {"files": [renamed | {"previous_filename": ""}]}):
            api = Mock()
            api.get.return_value = value
            self.assertFalse(verification.same_validation_policy(current, prior, api))

    def test_invalid_remote_records_do_not_produce_reuse(self):
        now = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        current = {"head_sha": REVISION, "run_id": 9, "repository": "example/test", "default_branch": "main",
                   "enabled": True, "ref": REVISION, "binding": DIGEST + ":" + DIGEST,
                   "image_version": "1.2", "service": "yueboard", "validation_jobs": ["validate-yueboard"]}
        run = {"id": 7, "run_attempt": 1, "head_repository": {"full_name": current["repository"]},
               "head_sha": REVISION, "path": verification.WORKFLOW_PATH, "event": "workflow_dispatch",
               "head_branch": "main", "status": "completed", "conclusion": "success",
               "created_at": now.isoformat(), "display_title": "Build & publish images yueboard " + REVISION}
        self.assertTrue(verification.eligible_run(current, run, now))
        for change in ({"id": True}, {"run_attempt": 0}, {"head_repository": []}, {"head_sha": []},
                       {"created_at": "invalid"}, {"created_at": "2026-01-01"}):
            self.assertFalse(verification.eligible_run(current, run | change, now))
        for response in (None, {}, {"workflow_runs": [None]}, {"workflow_runs": [{"display_title": []}]}):
            api = Mock()
            api.get.return_value = response
            self.assertIsNone(verification.reusable_run(current, api, now))
        for jobs in ([], {}, {"jobs": [None], "total_count": 1}):
            api = Mock()
            api.get.side_effect = [{"workflow_runs": [run]}, jobs]
            self.assertIsNone(verification.reusable_run(current, api, now))
