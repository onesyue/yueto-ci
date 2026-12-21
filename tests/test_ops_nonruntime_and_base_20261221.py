"""Signed-ledger YueOps migration_base resolution and pure non-runtime admission."""
from __future__ import annotations

import copy
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from pytest_shards import cli as shard_cli
from pytest_shards.reporting import envelope
from pytest_shards.support import encoded, seal, sha, source_evidence

BASE_SPEC = importlib.util.spec_from_file_location("ci_check_ops_base", ROOT / "scripts/ci_check_ops_base.py")
assert BASE_SPEC is not None and BASE_SPEC.loader is not None
OPS_BASE = importlib.util.module_from_spec(BASE_SPEC)
BASE_SPEC.loader.exec_module(OPS_BASE)

EV_SPEC = importlib.util.spec_from_file_location("verification_evidence_nr", ROOT / "scripts/verification-evidence.py")
assert EV_SPEC is not None and EV_SPEC.loader is not None
EV = importlib.util.module_from_spec(EV_SPEC)
EV_SPEC.loader.exec_module(EV)


class _SignedRepoFixture:
    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.gpg = shutil.which("gpg")
        if self.gpg is None:
            raise AssertionError("gpg is required for commit signature tests")
        self.gnupghome = base_dir / "gpg"
        self.gnupghome.mkdir(mode=0o700)
        self.env = {
            **os.environ,
            "GNUPGHOME": str(self.gnupghome),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        subprocess.run(
            [
                self.gpg, "--batch", "--pinentry-mode", "loopback", "--passphrase", "",
                "--quick-generate-key", "Fixture <fixture@example.invalid>", "ed25519", "sign", "0",
            ],
            env=self.env,
            check=True,
            capture_output=True,
        )
        listing = subprocess.check_output([self.gpg, "--with-colons", "--list-keys"], env=self.env)
        self.fingerprint = next(
            line.split(b":")[9].decode() for line in listing.splitlines() if line.startswith(b"fpr:")
        )
        self.key_bytes = subprocess.check_output([self.gpg, "--export", self.fingerprint], env=self.env)
        self.policy_root = base_dir / "policy-root"
        self.policy_dir = self.policy_root / "policy"
        self.write_trust(self.policy_dir)

    def write_trust(self, policy_dir: Path) -> None:
        policy_dir.mkdir(parents=True, exist_ok=True)
        (policy_dir / "yueops-owner.gpg").write_bytes(self.key_bytes)
        (policy_dir / "yueops-owner-signers.json").write_text(
            json.dumps({
                "schema": 1,
                "signer": self.fingerprint,
                "primary": self.fingerprint,
                "keyring_sha256": source_evidence.digest(self.key_bytes),
            }) + "\n",
            encoding="utf-8",
        )

    def init_repo(self, path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        self.git(path, "init", "-q", "-b", "master")
        self.git(path, "config", "user.name", "Fixture")
        self.git(path, "config", "user.email", "fixture@example.invalid")
        self.git(path, "config", "user.signingkey", self.fingerprint)
        self.git(path, "config", "gpg.program", self.gpg)
        return path

    def git(self, repo: Path, *args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(repo), *args],
            env=self.env,
            stderr=subprocess.PIPE,
            text=True,
        ).strip()

    def commit(self, repo: Path, files: dict[str, str], message: str, *, signed: bool = True) -> str:
        for rel, content in files.items():
            dest = repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
            self.git(repo, "add", "--", rel)
        self.git(repo, "commit", "-qm", message, "-S" if signed else "--no-gpg-sign")
        return self.git(repo, "rev-parse", "HEAD")


class SignedOpsBaseTest(unittest.TestCase):
    def test_post_validation_allowlist_includes_ops_base_helper(self) -> None:
        self.assertIn("scripts/ci_check_ops_base.py", EV.POST_VALIDATION_PATHS)
        self.assertTrue(EV.is_post_validation_path("scripts/ci_check_ops_base.py"))
        self.assertNotIn("ci_check_ops_base.py", (ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8"))

    def test_resolves_signed_desired_ancestor_and_rejects_non_ancestor_or_tamper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "yueto"
            (root / "scripts").mkdir(parents=True)
            ops = root / "yueops"
            ops.mkdir()
            git_env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Fixture",
                "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                "GIT_COMMITTER_NAME": "Fixture",
                "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            }
            subprocess.run(["git", "-C", str(ops), "init", "-q", "-b", "master"], env=git_env, check=True)
            (ops / "README.md").write_text("c1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(ops), "add", "README.md"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(ops), "-c", "commit.gpgsign=false", "commit", "-qm", "c1"], env=git_env, check=True)
            c1 = subprocess.check_output(["git", "-C", str(ops), "rev-parse", "HEAD"], text=True).strip()

            (ops / "docs").mkdir()
            (ops / "docs/a.md").write_text("c2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(ops), "add", "docs/a.md"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(ops), "-c", "commit.gpgsign=false", "commit", "-qm", "c2"], env=git_env, check=True)
            c2 = subprocess.check_output(["git", "-C", str(ops), "rev-parse", "HEAD"], text=True).strip()

            (ops / "docs/b.md").write_text("c3\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(ops), "add", "docs/b.md"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(ops), "-c", "commit.gpgsign=false", "commit", "-qm", "c3"], env=git_env, check=True)
            c3 = subprocess.check_output(["git", "-C", str(ops), "rev-parse", "HEAD"], text=True).strip()

            reader_path = root / "scripts/release-yaml.py"
            reader_path.write_text(
                f"""
import os
from pathlib import Path
assert Path(os.environ['YUETO_ROOT']) == Path(__file__).resolve().parents[1]
def verified_desired():
    return {{"ops": {c2!r}}}, b"snapshot"
def desired_revision(record, target):
    assert target == "yueops"
    return record["ops"]
def assert_desired_unchanged(snapshot):
    assert snapshot == b"snapshot"
""",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"YUETO_ROOT": "/unrelated"}):
                # Ancestor (multi-commit wave) and identical both resolve to c2.
                self.assertEqual(OPS_BASE.resolve_ops_base(root, c3), c2)
                self.assertEqual(OPS_BASE.resolve_ops_base(root, c2), c2)
                self.assertEqual(os.environ["YUETO_ROOT"], "/unrelated")

            # Older historical candidate c1 is NOT a descendant of desired c2; must fail without gh.
            with patch.object(OPS_BASE.subprocess, "run", wraps=subprocess.run) as sp_run:
                with self.assertRaisesRegex(ValueError, "not an ancestor"):
                    OPS_BASE.resolve_ops_base(root, c1)
                self.assertFalse(any(call.args[0][0] == "gh" for call in sp_run.call_args_list))

            # Remote-only candidate SHA falls back to gh api compare.
            remote_sha = "f" * 40
            for status, ok in (("ahead", True), ("identical", True), ("behind", False), ("diverged", False)):
                fake_gh = subprocess.CompletedProcess(["gh"], 0, stdout=f"{status}\n", stderr="")
                real_run = subprocess.run

                def run_with_fake_gh(cmd, *a, _fake=fake_gh, **kw):
                    if cmd[0] == "gh":
                        return _fake
                    return real_run(cmd, *a, **kw)

                with self.subTest(status=status), patch.object(OPS_BASE.subprocess, "run", side_effect=run_with_fake_gh):
                    if ok:
                        self.assertEqual(OPS_BASE.resolve_ops_base(root, remote_sha), c2)
                    else:
                        with self.assertRaisesRegex(ValueError, "not an ancestor"):
                            OPS_BASE.resolve_ops_base(root, remote_sha)

            # Tampered snapshot fails closed.
            reader_path.write_text(
                reader_path.read_text(encoding="utf-8").replace(
                    'assert snapshot == b"snapshot"', 'raise ValueError("snapshot changed")'
                ),
                encoding="utf-8",
            )
            cli = subprocess.run(
                [sys.executable, str(ROOT / "scripts/ci_check_ops_base.py"), "--root", str(root), "--candidate", c3],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cli.returncode, 2)
            self.assertEqual(cli.stdout, "")

    def test_ci_check_sh_prefers_signed_desired_base_and_falls_back_to_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            temp = Path(tmp)
            policy = temp / "yueto-ci"
            scripts = policy / "scripts"
            scripts.mkdir(parents=True)
            (scripts / "ci-check.sh").write_text((ROOT / "scripts/ci-check.sh").read_text(encoding="utf-8"), encoding="utf-8")
            (scripts / "ci_check_board.py").write_text('print("b" * 40)\n', encoding="utf-8")
            (scripts / "ci_check_remote.py").write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
            ops_base_stub = scripts / "ci_check_ops_base.py"
            ops_base_stub.write_text('print("a" * 40)\n', encoding="utf-8")

            bin_dir = temp / "bin"
            bin_dir.mkdir()
            gh_stub = bin_dir / "gh"
            gh_stub.write_text('#!/bin/sh\nprintf "%s\\n" "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"\n', encoding="utf-8")
            gh_stub.chmod(0o755)

            subprocess.run(["git", "init", "-q", "-b", "lane/test", str(policy)], check=True)
            subprocess.run(["git", "-C", str(policy), "add", "scripts"], check=True)
            subprocess.run(
                ["git", "-C", str(policy), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "init"],
                check=True,
            )
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "YUETO_ROOT": str(temp),
            }
            env.pop("CI_CHECK_MIGRATION_BASE", None)

            # 1) Signed release.yaml base succeeds -> uses a*40 instead of first parent e*40.
            ran = subprocess.run(
                ["bash", str(scripts / "ci-check.sh"), "yueops", "c" * 40],
                env={**env, "CI_CHECK_OUTPUT": str(temp / "out1")},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ran.returncode, 0, ran.stderr)
            fields = dict(zip(json.loads(ran.stdout)[::2], json.loads(ran.stdout)[1::2]))
            self.assertEqual(fields["--base"], "a" * 40)
            self.assertIn(f"ci-check: migration_base={'a' * 40} (signed release.yaml)", ran.stderr)

            # 2) Signed release.yaml base exits non-zero -> falls back to first parent e*40.
            ops_base_stub.write_text("import sys\nsys.exit(2)\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(policy), "add", "scripts/ci_check_ops_base.py"], check=True)
            subprocess.run(
                ["git", "-C", str(policy), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "fallback"],
                check=True,
            )
            ran_fb = subprocess.run(
                ["bash", str(scripts / "ci-check.sh"), "yueops", "c" * 40],
                env={**env, "CI_CHECK_OUTPUT": str(temp / "out2")},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ran_fb.returncode, 0, ran_fb.stderr)
            fields_fb = dict(zip(json.loads(ran_fb.stdout)[::2], json.loads(ran_fb.stdout)[1::2]))
            self.assertEqual(fields_fb["--base"], "e" * 40)
            self.assertIn(f"ci-check: migration_base={'e' * 40} (first parent)", ran_fb.stderr)


class NonRuntimeAdmissionAndJoinTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.signer = _SignedRepoFixture(self.base)
        self.repo = self.signer.init_repo(self.base / "yueops")
        self.board_sha = "b" * 40
        policy_head = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
        self.wf_env = patch.dict(
            os.environ,
            {
                **self.signer.env,
                "GITHUB_SHA": policy_head,
                "GITHUB_RUN_ID": "50761558497",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_REPOSITORY": "onesyue/yueto-ci",
                "RUNNER_OS": "Linux",
                "RUNNER_ARCH": "X64",
            },
        )
        self.wf_env.start()
        self.addCleanup(self.wf_env.stop)
        self.trust_patch = patch.object(source_evidence, "ROOT", self.signer.policy_root)
        self.trust_patch.start()
        self.addCleanup(self.trust_patch.stop)

    def _nonruntime_targets(self, ref: str, *, matrix: list | None = None) -> dict:
        return {
            "matrix": [] if matrix is None else matrix,
            "validation_matrix": [],
            "has_builds": bool(matrix),
            "ops_non_runtime_only": True,
            "ops_source_ref": ref,
        }

    def test_signed_non_runtime_expand_envelope_and_join_succeed(self) -> None:
        sha_signed = self.signer.commit(self.repo, {"docs/notes.md": "# doc\n"}, "signed doc", signed=True)
        for validation_only in (True, False):
            with self.subTest(validation_only=validation_only):
                admission = shard_cli.expand(
                    self._nonruntime_targets(sha_signed),
                    self.repo,
                    self.board_sha,
                    "ubuntu-24.04",
                    20,
                    16,
                    validation_only=validation_only,
                )
                self.assertEqual(admission["mode"], "none")
                self.assertIs(admission["non_runtime_only"], True)
                self.assertEqual(admission["source_revision"], sha_signed)
                self.assertEqual(admission["board_revision"], self.board_sha)
                self.assertIsNone(admission["ops_plan"])
                self.assertEqual(admission["validation_matrix"], [])
                self.assertEqual(admission["max_parallel"], 1)
                envelope(admission)

                for result_state in ("skipped", "success"):
                    verdict = shard_cli.join(
                        admission,
                        self.base / "empty-evidence",
                        result_state,
                        admission["admission_sha256"],
                        source=self.repo,
                    )
                    self.assertEqual(verdict["status"], "COMPLETE")
                    self.assertIs(verdict["non_runtime_only"], True)
                    self.assertIs(verdict["release_acceptance"], not validation_only)

                with self.assertRaisesRegex(ValueError, "selected validation matrix did not succeed"):
                    shard_cli.join(
                        admission,
                        self.base / "empty-evidence",
                        "failure",
                        admission["admission_sha256"],
                        source=self.repo,
                    )

    def test_unsigned_or_forged_empty_matrix_never_bypasses_gates(self) -> None:
        sha_unsigned = self.signer.commit(self.repo, {"docs/unsigned.md": "bad\n"}, "unsigned", signed=False)
        for validation_only in (True, False):
            with self.subTest(validation_only=validation_only):
                with self.assertRaises(ValueError):
                    shard_cli.expand(
                        self._nonruntime_targets(sha_unsigned),
                        self.repo,
                        self.board_sha,
                        "ubuntu-24.04",
                        20,
                        16,
                        validation_only=validation_only,
                    )

        # Empty validation_matrix without ops_non_runtime_only is rejected.
        with self.assertRaisesRegex(ValueError, "empty or invalid validation matrix"):
            shard_cli.expand(
                {"matrix": [], "validation_matrix": [], "has_builds": False},
                self.repo,
                self.board_sha,
                "ubuntu-24.04",
                20,
                16,
                validation_only=True,
            )

        # Empty validation_matrix with non-empty image build matrix is rejected.
        sha_signed = self.signer.commit(self.repo, {"docs/ok.md": "ok\n"}, "signed", signed=True)
        with self.assertRaisesRegex(ValueError, "empty or invalid validation matrix"):
            shard_cli.expand(
                self._nonruntime_targets(
                    sha_signed,
                    matrix=[{"service": "yue-bot", "repo": "onesyue/yueops", "ref": sha_signed, "validation": "yueops"}],
                ),
                self.repo,
                self.board_sha,
                "ubuntu-24.04",
                20,
                16,
                validation_only=False,
            )

        # Non-empty matrix still requires validation_result == "success" (never "skipped").
        non_empty = {
            "schema": 1,
            "identity": shard_cli.workflow_identity(),
            "mode": "none",
            "source_revision": None,
            "board_revision": self.board_sha,
            "ops_plan": None,
            "validation_matrix": [{"validation": "yueboard", "repo": "onesyue/yueboard", "ref": "d" * 40, "board_role": "race"}],
            "max_parallel": 1,
        }
        seal(non_empty, "admission_sha256")
        envelope(non_empty)
        with self.assertRaisesRegex(ValueError, "selected validation matrix did not succeed"):
            shard_cli.join(non_empty, self.base / "ev", "skipped", non_empty["admission_sha256"])

        # Envelope rejects empty validation_matrix without non_runtime_only + 40-hex source_revision.
        for bad in (
            {**copy.deepcopy(non_empty), "validation_matrix": []},
            {**copy.deepcopy(non_empty), "validation_matrix": [], "non_runtime_only": True, "source_revision": "short"},
        ):
            bad.pop("admission_sha256", None)
            bad["admission_sha256"] = sha(encoded(bad))
            with self.assertRaisesRegex(ValueError, "missing selected validators"):
                envelope(bad)

    def test_ci_check_local_short_circuits_signed_non_runtime_without_docker(self) -> None:
        spec = importlib.util.spec_from_file_location("ci_check_local_nr", ROOT / "scripts/ci_check_local.py")
        assert spec is not None and spec.loader is not None
        local_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(local_mod)

        policy_copy = self.base / "policy-copy"
        shutil.copytree(
            ROOT,
            policy_copy,
            symlinks=True,
            ignore=shutil.ignore_patterns(".git", ".lane", "__pycache__"),
        )
        self.signer.write_trust(policy_copy / "policy")
        self.signer.init_repo(policy_copy)
        self.signer.git(policy_copy, "add", ".")
        self.signer.git(policy_copy, "commit", "-qm", "policy copy", "--no-gpg-sign")
        policy_sha = self.signer.git(policy_copy, "rev-parse", "HEAD")

        base_sha = self.signer.commit(self.repo, {"README.md": "v1\n"}, "base", signed=True)
        head_sha = self.signer.commit(self.repo, {"docs/guide.md": "v2\n"}, "doc edit", signed=True)
        board_repo = self.signer.init_repo(self.base / "yueboard")
        board_sha = self.signer.commit(board_repo, {"README.md": "board\n"}, "board", signed=True)

        with patch.dict(os.environ, {"GITHUB_SHA": policy_sha}), patch.object(shard_cli, "ROOT", policy_copy):
            # Generate admission via subprocess against policy_copy so workflow_identity matches policy_copy HEAD.
            targets_path = self.base / "targets.json"
            targets_path.write_text(json.dumps(self._nonruntime_targets(head_sha)), encoding="utf-8")
            expanded = subprocess.run(
                [
                    sys.executable,
                    str(policy_copy / "scripts/pytest-shards.py"),
                    "expand",
                    "--targets", str(targets_path),
                    "--source", str(self.repo),
                    "--board", board_sha,
                    "--runner", "ubuntu-24.04",
                    "--capacity", "20",
                    "--shards", "16",
                    "--validation-only",
                ],
                env={**os.environ, "GITHUB_SHA": policy_sha},
                capture_output=True,
                text=True,
                check=True,
            )
            admission_path = self.base / "admission.json"
            admission_path.write_text(expanded.stdout, encoding="utf-8")
            local_out = self.base / "local"

            with patch.object(local_mod, "execute_container", side_effect=AssertionError("docker must not run")):
                code = local_mod.run(self.repo, board_repo, policy_copy, admission_path, local_out, base_sha)
            self.assertEqual(code, 0)
            self.assertEqual(local_mod.execution_status(self.base), (0, {}, True))
            self.assertTrue(local_mod.diagnostic_summary(self.base)["ok"])


if __name__ == "__main__":
    unittest.main()
