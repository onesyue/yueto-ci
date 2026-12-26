import contextlib
import importlib.util
import inspect
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from pytest_shards import policy_history, skip_bindings, support as admission_diagnostics
spec = importlib.util.spec_from_file_location("precheck", ROOT / "scripts/admission-precheck.py")
assert spec and spec.loader
PRE = importlib.util.module_from_spec(spec)
spec.loader.exec_module(PRE)
from pytest_shards.support import git as shard_git, shared_inputs


class AdmissionSummary(unittest.TestCase):
    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = PRE.main(["--repo", "yueops", "--base", "a" * 40, "--head", "b" * 40, *args])
        return code, out.getvalue(), err.getvalue()

    def test_accepted_and_unavailable_evidence_keep_distinct_exit_codes(self):
        with patch.object(PRE, "precheck", return_value=(True, "private-marker")):
            code, output, err = self.invoke("--summary", "json")
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(output), {
                "status": "accepted", "causes": [], "risk": "pass", "diagnostics": [],
            })
            self.assertEqual(self.invoke("--summary", "text"), (0, "准入通过\n", ""))
        with patch.object(PRE, "precheck", side_effect=PRE.support.EvidenceUnavailable("private-marker")):
            code, output, err = self.invoke("--summary", "json")
            self.assertEqual(code, 2)
            report = json.loads(output)
            self.assertEqual((report["status"], report["risk"]), ("error", "block"))
            self.assertEqual(report["causes"], [{"cause": "input", "count": 1}])
            self.assertEqual(report["diagnostics"][0]["code"], "input")
            self.assertIn("--base", report["diagnostics"][0]["hint"])
            self.assertIn("ADMISSION_ERROR:", err)
            self.assertNotIn("private-marker", output + err)

    def test_bound_inputs_warn_about_runtime_admission_without_rejecting(self):
        with patch.object(PRE.support, "git", return_value=b""), patch.object(PRE.support, "tree_inputs", return_value={}), \
                patch.object(PRE.support.source_evidence, "optional", return_value={"private-marker": True}), \
                patch.object(PRE.support.source_evidence, "validate_baseline"), \
                patch.object(policy_history, "skip_blob_precheck", return_value=[]):
            code, out, err = self.invoke("--json")
        self.assertEqual((code, err), (0, ""))
        report = json.loads(out)
        self.assertEqual((report["status"], report["risk"], report["causes"]), ("accepted", "warn", []))
        self.assertEqual(report["diagnostics"][0]["code"], "runtime_required")
        self.assertIn("运行时", report["diagnostics"][0]["hint"])
        self.assertNotIn("private-marker", out)

    def test_concise_rejection_keeps_action_outputs_without_raw_evidence(self):
        for message, cause in (
            ("skip baseline rejects the head: signature change", "skip_baseline"),
            ("source SHA is not a signed commit on the default branch: default branch ref is missing", "default_branch"),
            ("source SHA is not a signed commit on the default branch: unauthorized source signature", "signature"),
            ("unknown policy failure", "admission"),
            ("dependency_cooldown: pypi requests 2.32.0 released 2026-12-20 is younger than 7 days", "dependency_cooldown"),
            ("dependency_release_unknown: UNKNOWN release date for pypi requests 2.0.0", "dependency_release_unknown"),
        ):
            with self.subTest(cause=cause), tempfile.TemporaryDirectory() as directory:
                summary, output = Path(directory) / "summary", Path(directory) / "output"
                env = {"GITHUB_ACTIONS": "true", "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_OUTPUT": str(output)}
                with patch.dict(os.environ, env, clear=True), patch.object(
                        PRE, "precheck", return_value=(False, message + "\nprivate-marker")):
                    code, out, err = self.invoke("--summary", "json")
                self.assertEqual(code, 1)
                report = json.loads(out)
                self.assertEqual((report["status"], report["risk"]), ("rejected", "block"))
                self.assertEqual(report["causes"], [{"cause": cause, "count": 1}])
                self.assertEqual(report["diagnostics"][0]["code"], cause)
                self.assertTrue(report["diagnostics"][0]["hint"])
                self.assertTrue(err.startswith("::error::ADMISSION_REJECTED:"))
                self.assertNotIn("private-marker", out + err + summary.read_text())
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
            for invalid in (None, {}, "", [None]):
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

    def test_invalid_bound_baseline_preserves_skip_priority_and_error_codes(self):
        for skip, expected, cause in (
            ([], 1, "source_evidence"),
            (["private-marker"], 1, "skip_baseline"),
            (PRE.support.source_evidence.Rejected("private-marker"), 2, "source_evidence"),
        ):
            with self.subTest(expected=expected, cause=cause), patch.dict(os.environ, {}, clear=True), \
                    patch.object(PRE.support, "git"), patch.object(PRE.support, "tree_inputs", return_value={}), \
                    patch.object(PRE.support.source_evidence, "optional", return_value={"private-marker": True}), \
                    patch.object(policy_history, "skip_blob_precheck", side_effect=[skip]):
                code, out, err = self.invoke("--json")
                self.assertEqual(code, expected)
                self.assertIn("ADMISSION_REJECTED:" if code == 1 else "ADMISSION_ERROR:", err)
                report = json.loads(out)
                self.assertEqual(report["risk"], "block")
                self.assertEqual(report["diagnostics"][0]["code"], cause)
                self.assertIn("基线", report["diagnostics"][0]["hint"])
                self.assertNotIn("private-marker", out + err)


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

    def commit(self, message="fixture"):
        self.git("add", ".")
        self.git("-c", "commit.gpgsign=false", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", message, "--no-gpg-sign")
        return self.git("rev-parse", "HEAD")

    @contextlib.contextmanager
    def admitted_policy(self):
        with patch.object(PRE.support, "admit_signed_default_branch"), \
                patch.object(PRE.support.source_evidence, "optional", return_value=None), \
                patch.object(policy_history, "skip_blob_precheck", return_value=[]):
            yield

    def bump_requests(self, message="bump requests"):
        (self.source / "requirements.txt").write_text("requests==1.0.0\n")
        base = self.commit("pin requests")
        (self.source / "requirements.txt").write_text("requests==2.32.0\n")
        return base, self.commit(message)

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

    def test_young_bump_is_named_cooldown_and_ignores_worktree_dirt(self):
        frozen = datetime(2026, 12, 23, tzinfo=timezone.utc)
        base, head = self.bump_requests()
        (self.source / "requirements.txt").write_text("requests==1.0.0\n")
        with self.admitted_policy():
            accepted, reason = PRE.precheck(
                self.source, base, head, now=frozen,
                release_lookup=lambda *_args: "2026-12-20T00:00:00Z",
            )
        self.assertFalse(accepted)
        self.assertEqual(
            reason,
            "dependency_cooldown: pypi requests 2.32.0 released 2026-12-20 is younger than 7 days",
        )
        self.assertEqual(admission_diagnostics.admission_cause(reason), "dependency_cooldown")
        self.assertNotIn("1.0.0", reason)

    def test_unsigned_young_bump_stays_a_signature_rejection(self):
        frozen = datetime(2026, 12, 23, tzinfo=timezone.utc)
        base, head = self.bump_requests()
        accepted, reason = PRE.precheck(
            self.source, base, head, now=frozen,
            release_lookup=lambda *_args: "2026-12-20T00:00:00Z",
        )
        self.assertFalse(accepted)
        self.assertIn("unauthorized source signature", reason)
        self.assertNotIn("dependency_cooldown", reason)

    def test_skip_rejection_wins_over_a_young_dependency_bump(self):
        frozen = datetime(2026, 12, 23, tzinfo=timezone.utc)
        base, head = self.bump_requests()
        sentinel = (
            "tests/test_runtime_release_holds_20261009.py  old -> new  "
            "(tests/test_runtime_release_holds_20261009.py::"
            "test_native_dns_apply_noop_rollback_hold_lock_and_unknown_state)"
        )
        with patch.object(PRE.support, "admit_signed_default_branch"), \
                patch.object(PRE.support.source_evidence, "optional", return_value=None), \
                patch.object(policy_history, "skip_blob_precheck", return_value=[sentinel]):
            accepted, reason = PRE.precheck(
                self.source, base, head, now=frozen,
                release_lookup=lambda *_args: "2026-12-20T00:00:00Z",
            )
        self.assertFalse(accepted)
        self.assertIn(sentinel, reason)
        self.assertNotIn("dependency_cooldown", reason)

    def test_missing_release_date_is_unknown(self):
        frozen = datetime(2026, 12, 23, tzinfo=timezone.utc)
        base, head = self.bump_requests()
        with self.admitted_policy():
            accepted, reason = PRE.precheck(self.source, base, head, now=frozen)
        self.assertFalse(accepted)
        self.assertEqual(
            reason, "dependency_release_unknown: UNKNOWN release date for pypi requests 2.32.0",
        )
        self.assertEqual(admission_diagnostics.admission_cause(reason), "dependency_release_unknown")

    def test_advisory_citation_is_exempt_without_a_release_date(self):
        frozen = datetime(2026, 12, 23, tzinfo=timezone.utc)
        base, head = self.bump_requests("fix(deps): bump requests for CVE-2024-35195")
        with self.admitted_policy():
            accepted, reason = PRE.precheck(self.source, base, head, now=frozen)
        self.assertEqual((accepted, reason), (True, "signed default-branch commit admitted"))

    def test_committed_old_bump_ignores_a_younger_worktree(self):
        frozen = datetime(2026, 12, 23, tzinfo=timezone.utc)
        (self.source / "requirements.txt").write_text("requests==1.0.0\n")
        base = self.commit("pin requests")
        (self.source / "requirements.txt").write_text("requests==2.0.0\n")
        head = self.commit("bump requests")
        (self.source / "requirements.txt").write_text("requests==9.9.9\n")

        def lookup(_ecosystem, _package, version):
            return {"2.0.0": "2020-01-01T00:00:00Z", "9.9.9": "2026-12-22T00:00:00Z"}[version]

        with self.admitted_policy():
            accepted, reason = PRE.precheck(
                self.source, base, head, now=frozen, release_lookup=lookup,
            )
        self.assertEqual((accepted, reason), (True, "signed default-branch commit admitted"))

    def test_cli_registry_rejects_a_young_bump_and_admits_an_old_one(self):
        frozen = datetime(2026, 12, 23, tzinfo=timezone.utc)
        base, head = self.bump_requests()
        registry = self.source / "release-registry.json"
        argv = [
            "--repo", "yueops", "--source", str(self.source),
            "--base", base, "--head", head, "--release-registry", str(registry),
        ]
        registry.write_text(
            json.dumps({"pypi": {"requests": {"2.32.0": "2026-12-20T00:00:00Z"}}}),
            encoding="utf-8",
        )
        with self.admitted_policy(), patch("dependency_cooldown._coerce_now", return_value=frozen), \
                patch.dict(os.environ, {}, clear=True):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = PRE.main(argv)
        self.assertEqual(code, 1)
        self.assertIn("dependency_cooldown: pypi requests 2.32.0", err.getvalue())
        self.assertNotIn(registry.name, err.getvalue())
        with self.admitted_policy(), patch("dependency_cooldown._coerce_now", return_value=frozen), \
                patch.dict(os.environ, {}, clear=True):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = PRE.main([*argv, "--json"])
        self.assertEqual(code, 1)
        report = json.loads(out.getvalue())
        self.assertEqual(report["causes"], [{"cause": "dependency_cooldown", "count": 1}])
        self.assertIn("7", report["diagnostics"][0]["hint"])
        self.assertIn("\u4f9d\u8d56\u51b7\u5374\u671f\u672a\u5230", err.getvalue())
        registry.write_text(
            json.dumps({"pypi": {"requests": {"2.32.0": "2020-01-01T00:00:00Z"}}}),
            encoding="utf-8",
        )
        with self.admitted_policy(), patch.dict(os.environ, {}, clear=True):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = PRE.main(argv)
        self.assertEqual((code, err.getvalue()), (0, ""))
        self.assertIn("ADMISSION_ACCEPTED", out.getvalue())

    def test_cli_without_a_registry_reports_unknown(self):
        base, head = self.bump_requests()
        argv = ["--repo", "yueops", "--source", str(self.source), "--base", base, "--head", head, "--json"]
        with self.admitted_policy(), patch.dict(os.environ, {}, clear=True):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = PRE.main(argv)
        self.assertEqual(code, 1)
        report = json.loads(out.getvalue())
        self.assertEqual(report["causes"], [{"cause": "dependency_release_unknown", "count": 1}])
        self.assertIn("\u4e0d\u5f97\u653e\u884c", report["diagnostics"][0]["hint"])
        self.assertIn("依赖发布日期未知", err.getvalue())
        self.assertNotIn("2.32.0", out.getvalue() + err.getvalue())

    def test_unreadable_release_registry_is_an_input_error(self):
        base, head = self.bump_requests()
        registry = self.source / "release-registry.json"
        registry.write_text("{", encoding="utf-8")
        argv = [
            "--repo", "yueops", "--source", str(self.source),
            "--base", base, "--head", head, "--release-registry", str(registry),
        ]
        with patch.dict(os.environ, {}, clear=True):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = PRE.main(argv)
        self.assertEqual((code, out.getvalue()), (2, ""))
        self.assertIn("ADMISSION_ERROR:", err.getvalue())
        self.assertNotIn(registry.name, err.getvalue())
        self.assertNotIn("release registry", err.getvalue())
