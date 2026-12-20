import contextlib
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import admission_diagnostics
spec = importlib.util.spec_from_file_location("precheck", ROOT / "scripts/admission-precheck.py")
assert spec and spec.loader
PRE = importlib.util.module_from_spec(spec)
spec.loader.exec_module(PRE)
from pytest_shards import policy_history, skip_bindings
from pytest_shards.support import git as shard_git, shared_inputs


class AdmissionSummary(unittest.TestCase):
    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = PRE.main(["--repo", "yueops", "--base", "a" * 40, "--head", "b" * 40, *args])
        return code, out.getvalue(), err.getvalue()

    def test_json_tracks_only_the_admission_path_taken(self):
        for bound in (None, {"private-marker": True}):
            with self.subTest(bound=bound), patch.object(PRE.support, "git"), \
                    patch.object(PRE.support, "tree_inputs", return_value={}), \
                    patch.object(PRE.support.source_evidence, "optional", return_value=bound), \
                    patch.object(PRE.support.source_evidence, "validate_baseline") as baseline, \
                    patch.object(PRE.support, "admit_signed_default_branch") as signed, \
                    patch.object(policy_history, "skip_blob_precheck", return_value=[]) as skip:
                code, out, err = self.invoke("--json")
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(json.loads(out), {
                    "status": "accepted",
                    "checked_rules": [
                        "base_commit", "head_commit", "source_tree", "source_evidence",
                        "signed_default_branch" if bound is None else "source_baseline",
                        "skip_baseline",
                    ],
                    "skipped_inputs": ({"source_evidence": 1, "skip_evidence": 1}
                                       if bound is None else {"skip_evidence": 1}),
                    "violations": {},
                })
                self.assertEqual(signed.called, bound is None)
                self.assertEqual(baseline.called, bound is not None)
                skip.assert_called_once()

    def test_json_redacts_invalid_arguments_and_malformed_git_tree(self):
        for args in (("--repo", "private-marker"), ("--unknown=private-marker",),
                     ("--summary", "text"), ("--head", "a" * 39 + "\n")):
            with self.subTest(args=args), patch.object(PRE.support, "git"):
                code, out, err = self.invoke("--json", *args)
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(out)["status"], "error")
                self.assertNotIn("private-marker", out + err)
        for raw in (b"private-marker\0", b"100644 blob bad\tprivate-marker\0", b"\xff\0"):
            with self.subTest(raw=raw), patch.object(PRE.support, "git", return_value=raw), \
                    patch.object(PRE.support.source_evidence, "optional") as optional:
                code, out, err = self.invoke("--json")
                self.assertEqual(code, 2)
                report = json.loads(out)
                self.assertEqual(report["violations"], {"input": 1})
                self.assertEqual(report["checked_rules"][-1], "source_tree")
                self.assertNotIn("private-marker", out + err)
                optional.assert_not_called()

    def test_accepted_and_unavailable_evidence_keep_distinct_exit_codes(self):
        with patch.object(PRE, "precheck", return_value=(True, "private-marker")):
            self.assertEqual(self.invoke("--summary", "json"),
                             (0, '{"causes":[],"status":"accepted"}' + "\n", ""))
            self.assertEqual(self.invoke("--summary", "text"), (0, "准入通过\n", ""))
        with patch.object(PRE, "precheck", side_effect=PRE.support.EvidenceUnavailable("private-marker")):
            code, output, err = self.invoke("--summary", "json")
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(output), {"status": "error", "causes": [{"cause": "input", "count": 1}]})
            self.assertIn("ADMISSION_ERROR:", err)
            self.assertNotIn("private-marker", err)

    def test_concise_rejection_keeps_action_outputs_without_raw_evidence(self):
        for message, cause in (
            ("skip baseline rejects the head: signature change", "skip_baseline"),
            ("source SHA is not a signed commit on the default branch: default branch ref is missing", "default_branch"),
            ("source SHA is not a signed commit on the default branch: unauthorized source signature", "signature"),
            ("unknown policy failure", "admission"),
        ):
            with self.subTest(cause=cause), tempfile.TemporaryDirectory() as directory:
                summary, output = Path(directory) / "summary", Path(directory) / "output"
                env = {"GITHUB_ACTIONS": "true", "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_OUTPUT": str(output)}
                with patch.dict(os.environ, env, clear=True), patch.object(
                        PRE, "precheck", return_value=(False, message + "\nprivate-marker")):
                    code, out, err = self.invoke("--summary", "json")
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(out), {"status": "rejected", "causes": [{"cause": cause, "count": 1}]})
                self.assertTrue(err.startswith("::error::ADMISSION_REJECTED:"))
                self.assertNotIn("private-marker", err + summary.read_text())
                self.assertEqual(output.read_text(), "admission_rejected=true\n")
                self.assertEqual(admission_diagnostics.admission_cause(summary.read_text().split(": ", 1)[1].strip()),
                                 cause)

    def test_diagnostic_write_failure_preserves_rejection_without_echoing_details(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {"GITHUB_OUTPUT": directory}, clear=True), patch.object(
                PRE, "precheck", return_value=(False, '{"password":"private-marker"}')):
            code, out, err = self.invoke()
            self.assertEqual((code, out), (1, ""))
            self.assertIn("ADMISSION_REJECTED:", err)
            self.assertIn("ADMISSION_ERROR:", err)
            self.assertNotIn(directory, err)
            self.assertNotIn("private-marker", err)

    def test_malformed_skip_evidence_cannot_admit_a_signed_commit(self):
        with patch.object(PRE.support, "git"), patch.object(PRE.support, "tree_inputs", return_value={}), \
                patch.object(PRE.support.source_evidence, "optional", return_value=None), \
                patch.object(PRE.support, "admit_signed_default_branch"):
            for invalid in (None, {}, "", [None], ["  "]):
                with self.subTest(invalid=invalid), patch.object(policy_history, "skip_blob_precheck", return_value=invalid):
                    code, out, _ = self.invoke("--summary", "text")
                    self.assertEqual(code, 2)
                    self.assertIn("准入检查出错", out)

    def test_malformed_policy_json_is_an_input_error_before_signature_classification(self):
        with patch.object(PRE.support, "git"), patch.object(PRE.support, "tree_inputs", return_value={}), \
                patch.object(PRE.support.source_evidence, "optional",
                             side_effect=json.JSONDecodeError("private-marker", "", 0)), \
                patch.object(policy_history, "skip_blob_precheck", return_value=[]):
            code, out, err = self.invoke("--summary", "json")
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(out)["causes"], [{"cause": "input", "count": 1}])
            self.assertNotIn("private-marker", err)


class AdmissionPrecheck(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name)
        self.git("init", "-q", "-b", "master")
        (self.source / "pytest.ini").write_text("[pytest]\n")
        (self.source / "pyproject.toml").write_text("# dependencies\n")
        self.base = self.commit()
        # Small historical fixture; discovery, Git trees and the entire production
        # admission chain remain real. No production policy/seal is changed.
        self.baseline = {"common_inputs": shared_inputs(self.source, self.base)}
        real_skip_baseline = skip_bindings.skip_baseline

        def skip_baseline():
            # The fixture baseline only satisfies shared-input admission.
            # The skip binder must keep the production catalog, or this
            # precheck would not see the cases join rejects.
            if any(frame.function == "prepare_skip_bindings" for frame in inspect.stack()):
                return real_skip_baseline()
            return self.baseline

        patched = patch.object(skip_bindings, "skip_baseline", skip_baseline)
        patched.start()
        self.addCleanup(patched.stop)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.source), *args], stderr=subprocess.PIPE).decode().strip()

    def commit(self):
        self.git("add", ".")
        self.git("-c", "commit.gpgsign=false", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture", "--no-gpg-sign")
        return self.git("rev-parse", "HEAD")

    def test_json_skip_rejection_precedes_signature_and_keeps_actions_redacted(self):
        summary, output = self.source / "summary", self.source / "output"
        env = {"GITHUB_ACTIONS": "true", "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_OUTPUT": str(output)}
        argv = ["--repo", "yueops", "--source", str(self.source), "--base", self.base,
                "--head", self.base, "--json"]
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env), patch.object(
                policy_history, "skip_blob_precheck", return_value=["private-marker", self.base]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(PRE.main(argv), 1)
        report = json.loads(out.getvalue())
        self.assertEqual(report["status"], "rejected")
        self.assertEqual(report["violations"], {"skip_baseline": 2, "signature": 1})
        self.assertIn("::error::ADMISSION_REJECTED:", err.getvalue())
        self.assertIn("跳过用例基线不符", summary.read_text())
        self.assertEqual(output.read_text(), "admission_rejected=true\n")
        for marker in ("private-marker", self.base, str(self.source)):
            self.assertNotIn(marker, out.getvalue() + err.getvalue() + summary.read_text())

    def test_missing_source_and_malformed_committed_skip_evidence(self):
        evidence = self.source / skip_bindings.OPS_SKIP_EVIDENCE
        evidence.parent.mkdir(parents=True)
        evidence.write_text('{"private-marker":')
        head = self.commit()
        for source, rule in ((self.source / "private-marker", "base_commit"), (self.source, "skip_baseline")):
            out, err = io.StringIO(), io.StringIO()
            with self.subTest(rule=rule), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = PRE.main(["--json", "--repo", "yueops", "--source", str(source),
                                 "--base", self.base, "--head", head])
                self.assertEqual(code, 2)
                report = json.loads(out.getvalue())
                self.assertEqual(report["status"], "error")
                self.assertEqual(report["checked_rules"][-1], rule)
                self.assertNotIn("skip_evidence", report["skipped_inputs"])
                self.assertIn("input", report["violations"])
                self.assertNotIn("private-marker", out.getvalue() + err.getvalue())

    def test_unsigned_commit_on_master_is_rejected(self):
        (self.source / "tests").mkdir()
        (self.source / "tests" / "_helper.py").write_text("HELPER = 1\n")
        (self.source / "conftest.py").write_text("def pytest_configure(config):\n    return None\n")
        (self.source / "app.py").write_text("raise RuntimeError('must never execute')\n")
        head = self.commit()
        accepted, reason = PRE.precheck(self.source, self.base, head)
        self.assertFalse(accepted)
        self.assertIn("unauthorized source signature", reason)

    def test_worktree_dirt_is_ignored(self):
        (self.source / "pyproject.toml").write_text("uncommitted change")
        accepted, reason = PRE.precheck(self.source, self.base, self.base)
        self.assertFalse(accepted)
        self.assertIn("unauthorized source signature", reason)

    def test_changed_catalog_skip_is_not_a_blob_rejection(self):
        # Run 43210004432 rejected this reasoned skip under the old ledger.
        # The shard precheck no longer treats the moved blob as a rejection.
        # Admission still refuses this unsigned fixture.
        module = self.source / "tests" / "test_runtime_release_holds_20261009.py"
        module.parent.mkdir()
        module.write_text(
            "import pytest\n\n"
            "def test_native_dns_apply_noop_rollback_hold_lock_and_unknown_state():\n"
            "    pytest.skip('changed fixture skip')\n"
        )
        head = self.commit()
        self.assertEqual(policy_history.skip_blob_precheck(self.source, head), [])
        accepted, reason = PRE.precheck(self.source, self.base, head)
        self.assertFalse(accepted)
        self.assertIn("unauthorized source signature", reason)
        self.assertNotIn(
            "test_native_dns_apply_noop_rollback_hold_lock_and_unknown_state", reason)

    def test_skip_rejection_is_the_shard_function_result(self):
        sentinel = (
            "tests/test_runtime_release_holds_20261009.py  old -> new  "
            "(tests/test_runtime_release_holds_20261009.py::"
            "test_native_dns_apply_noop_rollback_hold_lock_and_unknown_state)"
        )
        with patch.object(policy_history, "skip_blob_precheck", return_value=[sentinel]) as called:
            accepted, reason = PRE.precheck(self.source, self.base, self.base)
        called.assert_called_once_with(self.source, self.base)
        self.assertFalse(accepted)
        self.assertIn(sentinel, reason)

    def test_invalid_sha_and_missing_object_are_input_errors(self):
        for revision in ("HEAD", "f" * 40):
            with patch("sys.argv", ["precheck", "--repo", "yueops", "--source", str(self.source),
                                    "--base", self.base, "--head", revision]):
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(PRE.main(), 2)

    def test_missing_default_branch_is_a_rejection_not_a_seal_error(self):
        self.git("update-ref", "-d", "refs/heads/master")
        with patch("sys.argv", ["precheck", "--repo", "yueops", "--source", str(self.source),
                                "--base", self.base, "--head", self.base]):
            with contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(PRE.main(), 1)
            self.assertIn("ADMISSION_REJECTED:", output.getvalue())
            self.assertIn("default branch ref is missing", output.getvalue())

    def test_available_nonancestor_remains_policy_rejection(self):
        self.git("checkout", "--orphan", "unrelated")
        (self.source / "pyproject.toml").write_text("unrelated history")
        unrelated = self.commit()
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            shard_git(self.source, "merge-base", "--is-ancestor", self.base, unrelated)
        self.assertEqual(caught.exception.returncode, 1)
        with patch("sys.argv", ["precheck", "--repo", "yueops", "--source", str(self.source),
                                "--base", self.base, "--head", unrelated]):
            with contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(PRE.main(), 1)
            self.assertIn("ADMISSION_REJECTED:", output.getvalue())
            self.assertIn("not on the default branch", output.getvalue())

    def test_cli_rejection_exit_and_marker(self):
        (self.source / "pyproject.toml").write_text("unsealed")
        head = self.commit()
        with patch("sys.argv", ["precheck", "--repo", "yueops", "--source", str(self.source),
                                "--base", self.base, "--head", head]), patch.dict(os.environ, {}, clear=True):
            with contextlib.redirect_stderr(io.StringIO()) as output:
                self.assertEqual(PRE.main(), 1)
            self.assertTrue(output.getvalue().startswith("ADMISSION_REJECTED:"))

    def test_annotation_summary_single_line_and_escape(self):
        summary = self.source / "summary"
        step_output = self.source / "output"
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_STEP_SUMMARY": str(summary),
                                     "GITHUB_OUTPUT": str(step_output)}):
            with contextlib.redirect_stderr(io.StringIO()) as output:
                admission_diagnostics.rejection("pyproject.toml changed\n::notice::100%")
        self.assertEqual(step_output.read_text(), "admission_rejected=true\n")
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertIn("::error::ADMISSION_REJECTED:", output.getvalue())
        self.assertIn("100%25", output.getvalue())
        self.assertTrue(summary.read_text().startswith("ADMISSION_REJECTED:"))

    def test_real_expand_failure_emits_marker_and_summary(self):
        summary = self.source / "summary"
        targets = self.source / "targets.json"
        targets.write_text('{}')
        env = dict(os.environ, GITHUB_ACTIONS="true", GITHUB_STEP_SUMMARY=str(summary))
        result = subprocess.run([sys.executable, str(ROOT / "scripts/pytest-shards.py"), "expand",
                                 "--targets", str(targets), "--board", "a" * 40,
                                 "--runner", "ubuntu-24.04", "--capacity", "2", "--shards", "2"],
                                env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("::error::ADMISSION_REJECTED:", result.stderr)
        self.assertIn("ADMISSION_REJECTED:", summary.read_text())
        self.assertIn("scripts/pytest-shards.py expand", (ROOT / ".github/workflows/build.yml").read_text())
