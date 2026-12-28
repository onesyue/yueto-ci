import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from pytest_shards.artifacts import select
from pytest_shards.config import SKIP_BASELINE
from pytest_shards.support import seal, source_evidence


class OpsRoleArtifacts(unittest.TestCase):
    def setUp(self):
        self.policy = "a" * 40
        self.admission = {
            "identity": {
                "run_id": "42",
                "run_attempt": "1",
                "policy_revision": self.policy,
            },
            "mode": "sharded",
            "validation_matrix": [
                {"validation": "yueops", "ops_role": role}
                for role in ("native", "serial")
            ]
            + [{"validation": "yueboard", "board_role": "quality"}],
        }
        self.artifacts = [
            {
                "name": f"ops-shard-42-{attempt}-{role}",
                "expired": False,
                "id": 10 * attempt + i,
                "created_at": f"2026-12-11T09:0{attempt}:17Z",
                "digest": "sha256:" + "b" * 64,
                "workflow_run": {"id": 42, "head_sha": self.policy},
            }
            for attempt in (1, 2)
            for i, role in enumerate(("native", "serial"), 1)
        ]

    def job(self, role, attempt, projected_attempt=None):
        step = {
            "name": f"Retain owned Ops evidence even after failure (attempt {attempt})",
            "number": 43,
            "status": "completed",
            "conclusion": "success",
            "started_at": f"2026-12-11T09:0{attempt}:10Z",
            "completed_at": f"2026-12-11T09:0{attempt}:30Z",
        }
        return {
            "run_id": 42,
            "run_attempt": projected_attempt or attempt,
            "name": "validate-yueops-" + role,
            "id": (projected_attempt or attempt) * 100 + (1 if role == "serial" else 2),
            "status": "completed",
            "conclusion": "success",
            "head_sha": self.policy,
            "steps": [step],
        }

    def selection(self, jobs, artifacts=None, current=2, builds=()):
        return select(
            self.admission,
            jobs,
            self.artifacts if artifacts is None else artifacts,
            current,
            builds,
        )

    def test_first_retained_jobs_and_complete_reruns(self):
        # In real run 48756212034, the failed-jobs retry projected successful jobs
        # under new job IDs and run_attempt=2 with their original executed steps.
        for plan, current, native, serial in [(1, 1, 1, 1), (1, 2, 1, 2), (2, 2, 2, 2)]:
            self.admission["identity"]["run_attempt"] = str(plan)
            chosen = self.selection(
                [
                    self.job("native", native, current),
                    self.job("serial", serial, current),
                ],
                current=current,
            )
            self.assertEqual(
                [chosen[r]["artifact_id"] for r in ("native", "serial")],
                [10 * native + 1, 10 * serial + 2],
            )
            self.assertEqual(chosen["native"]["latest_job_id"], 100 * current + 2)
            self.assertEqual(chosen["native"]["attempt"], str(native))

    def test_missing_expired_duplicate_or_wrong_identity_is_refused(self):
        jobs = [self.job("native", 1), self.job("serial", 2)]
        for change in (
            "missing",
            "expired",
            "duplicate",
            "wrong-run",
            "wrong-policy",
            "future",
            "cancelled",
            "duplicate-job",
            "before-plan",
            "no-upload",
            "unsuccessful-upload",
            "wrong-time",
            "wrong-digest",
            "wrong-artifact-run",
            "wrong-artifact-policy",
        ):
            with self.subTest(change=change):
                selected, items = copy.deepcopy(jobs), copy.deepcopy(self.artifacts)
                self.admission["identity"]["run_attempt"] = "1"
                if change == "missing":
                    items.pop()
                if change == "expired":
                    items[-1]["expired"] = True
                if change == "duplicate":
                    items.append(items[-1])
                if change == "wrong-run":
                    selected[-1]["run_id"] = 99
                if change == "wrong-policy":
                    selected[-1]["head_sha"] = "b" * 40
                if change == "future":
                    selected[-1]["run_attempt"] = 3
                if change == "cancelled":
                    selected[-1]["conclusion"] = "cancelled"
                if change == "duplicate-job":
                    selected.append(selected[-1])
                if change == "before-plan":
                    self.admission["identity"]["run_attempt"] = "2"
                if change == "no-upload":
                    selected[-1]["steps"].clear()
                if change == "unsuccessful-upload":
                    selected[-1]["steps"][0]["conclusion"] = "failure"
                if change == "wrong-time":
                    items[-1]["created_at"] = items[0]["created_at"]
                if change == "wrong-digest":
                    items[-1]["digest"] = None
                if change == "wrong-artifact-run":
                    items[-1]["workflow_run"]["id"] = 43
                if change == "wrong-artifact-policy":
                    items[-1]["workflow_run"]["head_sha"] = "b" * 40
                with self.assertRaises(ValueError):
                    self.selection(selected, items)

    def test_latest_failed_role_never_uses_green_predecessor(self):
        jobs = [self.job("native", 1), self.job("serial", 2)]
        jobs[-1]["conclusion"] = "failure"
        with self.assertRaises(ValueError):
            self.selection(jobs)
        jobs[-1]["steps"].append(
            {"name": "Owned pytest verdict for yueops-web", "conclusion": "failure"}
        )
        builds = [{"service": "yueops-web", "validation": "yueops"}]
        latest = self.selection(jobs, builds=builds)["serial"]
        self.assertEqual(
            (latest["artifact_id"], latest["job_conclusion"]), (22, "failure")
        )
        with self.assertRaises(ValueError):
            self.selection(jobs, self.artifacts[:-1])

    def test_validation_only_and_promote_verdict_boundaries(self):
        # 1) Passing validation_only requires every shard green and uploaded.
        vo_admission = copy.deepcopy(self.admission) | {"validation_only": True}
        green_jobs = [self.job("native", 1), self.job("serial", 1)]
        chosen_pass = select(
            vo_admission,
            green_jobs,
            self.artifacts,
            1,
            validation_result="success",
        )
        self.assertEqual(
            [(chosen_pass[r]["artifact_id"], chosen_pass[r]["job_conclusion"]) for r in ("native", "serial")],
            [(11, "success"), (12, "success")],
        )

        # Passing validation_only never accepts a failed shard, even with owned step markers.
        owned_failed_jobs = [self.job("native", 1), self.job("serial", 1)]
        owned_failed_jobs[-1]["conclusion"] = "failure"
        owned_failed_jobs[-1]["steps"].append(
            {"name": "Owned pytest verdict for yueops-web", "conclusion": "failure"}
        )
        builds = [{"service": "yueops-web", "validation": "yueops"}]
        with self.assertRaises(ValueError):
            select(
                vo_admission,
                owned_failed_jobs,
                self.artifacts,
                1,
                builds,
                validation_result="success",
            )

        # 2) Failing validation_only binds uploaded failed shard artifacts cleanly
        #    and tolerates unproduced artifacts on early-failed shards, while still
        #    enforcing provenance on every uploaded artifact.
        failed_jobs = [self.job("native", 1), self.job("serial", 1)]
        failed_jobs[-1]["conclusion"] = "failure"
        chosen_fail = select(
            vo_admission,
            failed_jobs,
            self.artifacts,
            1,
            validation_result="failure",
        )
        self.assertEqual(
            [(chosen_fail[r]["artifact_id"], chosen_fail[r]["job_conclusion"]) for r in ("native", "serial")],
            [(11, "success"), (12, "failure")],
        )

        # Tampered digest on an uploaded failed shard is still rejected.
        tampered_artifacts = copy.deepcopy(self.artifacts)
        tampered_artifacts[1]["digest"] = "sha256:" + "0" * 64
        tampered_artifacts[1]["workflow_run"]["id"] = 999
        with self.assertRaises(ValueError):
            select(
                vo_admission,
                failed_jobs,
                tampered_artifacts,
                1,
                validation_result="failure",
            )

        # Early failure before upload (e.g. native backend failure before native-start)
        # records None artifact_id on the failed shard while binding passing shards.
        early_fail_jobs = [self.job("native", 1), self.job("serial", 1)]
        early_fail_jobs[0]["conclusion"] = "failure"
        early_fail_jobs[0]["steps"][0]["conclusion"] = "failure"
        chosen_early = select(
            vo_admission,
            early_fail_jobs,
            [item for item in self.artifacts if not item["name"].endswith("-native")],
            1,
            validation_result="failure",
        )
        self.assertIsNone(chosen_early["native"]["artifact_id"])
        self.assertEqual(chosen_early["native"]["job_conclusion"], "failure")
        self.assertEqual(chosen_early["serial"]["artifact_id"], 12)

        # Empty builds (host/validation-only scope) with failed validation behaves identically.
        chosen_empty_builds = select(
            self.admission,
            failed_jobs,
            self.artifacts,
            1,
            (),
            validation_result="failure",
        )
        self.assertEqual(chosen_empty_builds["serial"]["job_conclusion"], "failure")
        self.assertEqual(chosen_empty_builds["serial"]["artifact_id"], 12)

        # 3) Promote / image-build runs (non-empty builds, not validation_only):
        #    Passing promote accepts green shards and owned-only failed shards;
        #    failing promote with unowned shard failure ALWAYS raises ValueError.
        promote_builds = [
            {"service": "yueops-web", "validation": "yueops"},
            {"service": "checkin-api", "validation": "yueops"},
        ]
        chosen_promote_green = select(
            self.admission,
            green_jobs,
            self.artifacts,
            1,
            promote_builds,
            validation_result="success",
        )
        self.assertEqual(
            [chosen_promote_green[r]["artifact_id"] for r in ("native", "serial")],
            [11, 12],
        )
        chosen_promote_owned = select(
            self.admission,
            owned_failed_jobs,
            self.artifacts,
            1,
            promote_builds,
            validation_result="success",
        )
        self.assertEqual(
            (chosen_promote_owned["serial"]["artifact_id"], chosen_promote_owned["serial"]["job_conclusion"]),
            (12, "failure"),
        )
        for result_state in ("success", "failure"):
            with self.subTest(promote_unowned_result=result_state), self.assertRaises(ValueError):
                select(
                    self.admission,
                    failed_jobs,
                    self.artifacts,
                    1,
                    promote_builds,
                    validation_result=result_state,
                )


class SelectOpsShardArtifactsCliAndPreflightTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gpg = shutil.which("gpg")
        if cls.gpg is None:
            raise AssertionError("gpg is required for signed Ops preflight tests")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        base = Path(cls.tmp.name)
        cls.gnupghome = base / "gpg"
        cls.gnupghome.mkdir(mode=0o700)
        cls.gpg_env = {
            **os.environ,
            "GNUPGHOME": str(cls.gnupghome),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        subprocess.run(
            [
                cls.gpg,
                "--batch",
                "--pinentry-mode",
                "loopback",
                "--passphrase",
                "",
                "--quick-generate-key",
                "Fixture <fixture@example.invalid>",
                "ed25519",
                "sign",
                "0",
            ],
            env=cls.gpg_env,
            check=True,
            capture_output=True,
        )
        listing = subprocess.check_output(
            [cls.gpg, "--with-colons", "--list-keys"], env=cls.gpg_env
        )
        cls.fpr = next(
            line.split(b":")[9].decode()
            for line in listing.splitlines()
            if line.startswith(b"fpr:")
        )
        cls.pubkey = subprocess.check_output(
            [cls.gpg, "--export", cls.fpr], env=cls.gpg_env
        )

    def _init_policy_clone(self, root: Path) -> tuple[Path, str]:
        policy = root / "policy-repo"
        (policy / "scripts").mkdir(parents=True)
        (policy / "policy").mkdir(parents=True)
        shutil.copytree(ROOT / "scripts/pytest_shards", policy / "scripts/pytest_shards")
        shutil.copytree(ROOT / "scripts/lib", policy / "scripts/lib")
        for name in (
            "select-ops-shard-artifacts.py",
            "pytest-shards.py",
            "source_evidence.py",
            "brand_literals.py",
        ):
            shutil.copy2(ROOT / "scripts" / name, policy / "scripts" / name)
        shutil.copytree(ROOT / "ci", policy / "ci")
        shutil.copy2(ROOT / SKIP_BASELINE, policy / SKIP_BASELINE)
        (policy / "policy/yueops-owner.gpg").write_bytes(self.pubkey)
        (policy / "policy/yueops-owner-signers.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "signer": self.fpr,
                    "primary": self.fpr,
                    "keyring_sha256": source_evidence.digest(self.pubkey),
                }
            )
            + "\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(policy), "init", "-q", "-b", "master"], env=self.gpg_env, check=True)
        subprocess.run(["git", "-C", str(policy), "add", "."], env=self.gpg_env, check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(policy),
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                "policy",
            ],
            env=self.gpg_env,
            check=True,
        )
        head = subprocess.check_output(
            ["git", "-C", str(policy), "rev-parse", "HEAD"], text=True
        ).strip()
        return policy, head

    def _init_ops_repo(self, root: Path, files: dict[str, str], *, signed: bool = True) -> tuple[Path, str]:
        ops = root / "ops"
        ops.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(ops), "init", "-q", "-b", "master"], env=self.gpg_env, check=True)
        subprocess.run(["git", "-C", str(ops), "config", "user.name", "Fixture"], env=self.gpg_env, check=True)
        subprocess.run(["git", "-C", str(ops), "config", "user.email", "fixture@example.invalid"], env=self.gpg_env, check=True)
        subprocess.run(["git", "-C", str(ops), "config", "user.signingkey", self.fpr], env=self.gpg_env, check=True)
        subprocess.run(["git", "-C", str(ops), "config", "gpg.program", self.gpg], env=self.gpg_env, check=True)
        for rel, content in files.items():
            dest = ops / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
            subprocess.run(["git", "-C", str(ops), "add", "--", rel], env=self.gpg_env, check=True)
        subprocess.run(
            ["git", "-C", str(ops), "commit", "-qm", "ops", "-S" if signed else "--no-gpg-sign"],
            env=self.gpg_env,
            check=True,
        )
        sha = subprocess.check_output(["git", "-C", str(ops), "rev-parse", "HEAD"], text=True).strip()
        return ops, sha

    def test_failed_validation_only_cli_joins_without_uncaught_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy, policy_sha = self._init_policy_clone(root)
            ops, ops_sha = self._init_ops_repo(root, {"pytest.ini": "[pytest]\n", "tests/test_a.py": "def test_a(): pass\n"})
            board_sha = "c" * 40
            context = {
                "run_id": "42",
                "run_attempt": "1",
                "policy_revision": policy_sha,
                "board_revision": board_sha,
                "runner_os": "Linux",
                "runner_arch": "X64",
                "runner_image": "yueops-ci-toolchain",
            }
            ops_plan = seal(
                {
                    "schema": 1,
                    "kind": "ops-pytest-module-plan",
                    "source_revision": ops_sha,
                    "context": context,
                    "pytest_ini_sha256": "a" * 64,
                    "entry_sha256": "d" * 64,
                    "recorder_sha256": "e" * 64,
                    "modules": {"tests/test_a.py": "f" * 64},
                    "assignments": [{"id": "ordinary-000", "modules": ["tests/test_a.py"]}],
                },
                "plan_sha256",
            )
            baseline_sha = source_evidence.digest((policy / SKIP_BASELINE).read_bytes())
            admission = seal(
                {
                    "schema": 1,
                    "identity": {
                        "run_id": "42",
                        "run_attempt": "1",
                        "policy_revision": policy_sha,
                    },
                    "mode": "sharded",
                    "validation_only": True,
                    "source_revision": ops_sha,
                    "board_revision": board_sha,
                    "ops_plan": ops_plan,
                    "common_inputs": {"pytest.ini": "e" * 40},
                    "skip_baseline_sha256": baseline_sha,
                    "skip_module_blobs": {"tests/test_a.py": "f" * 40},
                    "validation_matrix": [
                        {"validation": "yueops", "repo": "onesyue/yueops", "ref": ops_sha, "ops_role": role}
                        for role in ("native", "reference-ordinary-000", "ordinary-000")
                    ],
                },
                "admission_sha256",
            )
            admission_path = root / "ops-admission.json"
            admission_path.write_text(json.dumps(admission), encoding="utf-8")
            jobs = [
                {
                    "run_id": 42,
                    "run_attempt": 1,
                    "name": f"validate-yueops-{role}",
                    "id": 100 + idx,
                    "status": "completed",
                    "conclusion": "failure" if role == "ordinary-000" else "success",
                    "head_sha": policy_sha,
                    "steps": [
                        {
                            "name": "Retain owned Ops evidence even after failure (attempt 1)",
                            "status": "completed",
                            "conclusion": "success",
                            "started_at": "2026-12-28T09:01:10Z",
                            "completed_at": "2026-12-28T09:01:30Z",
                        }
                    ],
                }
                for idx, role in enumerate(("native", "reference-ordinary-000", "ordinary-000"), 1)
            ]
            artifacts = [
                {
                    "name": f"ops-shard-42-1-{role}",
                    "expired": False,
                    "id": 200 + idx,
                    "created_at": "2026-12-28T09:01:15Z",
                    "digest": "sha256:" + "b" * 64,
                    "workflow_run": {"id": 42, "head_sha": policy_sha},
                }
                for idx, role in enumerate(("native", "reference-ordinary-000", "ordinary-000"), 1)
            ]
            jobs_path = root / "jobs.json"
            artifacts_path = root / "artifacts.json"
            role_out = root / "ops-role-artifacts.json"
            jobs_path.write_text(json.dumps([{"jobs": jobs}]), encoding="utf-8")
            artifacts_path.write_text(json.dumps([{"artifacts": artifacts}]), encoding="utf-8")

            env = {
                **os.environ,
                "GITHUB_REPOSITORY": "onesyue/yueto-ci",
                "GITHUB_RUN_ID": "42",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_SHA": policy_sha,
                "ADMISSION_SHA256": admission["admission_sha256"],
                "BUILDS": "[]",
                "SELECTION": json.dumps([{"service": "yueops-web", "repo": "onesyue/yueops", "ref": ops_sha, "validation": "yueops"}]),
                "VALIDATION_RESULT": "failure",
            }
            sel = subprocess.run(
                [
                    sys.executable,
                    str(policy / "scripts/select-ops-shard-artifacts.py"),
                    str(admission_path),
                    str(jobs_path),
                    str(artifacts_path),
                    str(role_out),
                ],
                cwd=policy,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(sel.returncode, 0, sel.stderr)
            self.assertEqual(sel.stdout.strip(), "ids=201,202,203")
            self.assertNotIn("Traceback", sel.stderr)

            joined = subprocess.run(
                [
                    sys.executable,
                    str(policy / "scripts/pytest-shards.py"),
                    "join",
                    "--admission",
                    str(admission_path),
                    "--expected-sha",
                    admission["admission_sha256"],
                    "--role-artifacts",
                    str(role_out),
                    "--source",
                    str(ops),
                    "--evidence",
                    str(root / "ops-shard-evidence"),
                    "--validation-result",
                    "failure",
                ],
                cwd=policy,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(joined.returncode, 1)
            self.assertEqual(joined.stdout, "")
            self.assertNotIn("Traceback", joined.stderr)
            rejection = json.loads(joined.stderr)
            self.assertEqual(rejection["status"], "REJECTED")
            self.assertFalse(rejection["release_acceptance"])
            self.assertIn("selected validation matrix did not succeed (ordinary-000=failure)", rejection["problem"])

    def test_plan_preflight_checks_ops_inventory_when_present_and_verifies_signature(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8"))
        plan_steps = workflow["jobs"]["plan"]["steps"]
        names = [step.get("name", "") for step in plan_steps]
        checkout_idx = names.index("Checkout exact Ops source for module planning")
        preflight_idx = names.index("Preflight pure-stdlib Ops inventory")
        self.assertEqual(preflight_idx, checkout_idx + 1)
        preflight_script = plan_steps[preflight_idx]["run"]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy, _ = self._init_policy_clone(root)

            # 1) Historical rollback commit without generate-ops-inventory.py passes.
            ops_legacy, legacy_sha = self._init_ops_repo(root / "legacy", {"README.md": "legacy\n"})
            (policy / ".ops-shard-source").symlink_to(ops_legacy, target_is_directory=True)
            res_legacy = subprocess.run(
                ["bash", "-c", preflight_script],
                cwd=policy,
                env={**os.environ, "OPS_SOURCE": legacy_sha},
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(res_legacy.returncode, 0, res_legacy.stderr)
            (policy / ".ops-shard-source").unlink()

            # 2) Signed commit with clean generate-ops-inventory.py --check passes.
            ops_ok, ok_sha = self._init_ops_repo(
                root / "ok",
                {
                    "scripts/generate-ops-inventory.py": (
                        "import sys\nassert sys.argv[1:] == ['--check']\nprint('inventory ok')\n"
                    )
                },
            )
            (policy / ".ops-shard-source").symlink_to(ops_ok, target_is_directory=True)
            res_ok = subprocess.run(
                ["bash", "-c", preflight_script],
                cwd=policy,
                env={**os.environ, "OPS_SOURCE": ok_sha},
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
            self.assertIn("inventory ok", res_ok.stdout)
            (policy / ".ops-shard-source").unlink()

            # 3) Signed commit with drifted generate-ops-inventory.py --check fails fast.
            ops_bad, bad_sha = self._init_ops_repo(
                root / "bad",
                {"scripts/generate-ops-inventory.py": "import sys\nsys.exit(1)\n"},
            )
            (policy / ".ops-shard-source").symlink_to(ops_bad, target_is_directory=True)
            res_bad = subprocess.run(
                ["bash", "-c", preflight_script],
                cwd=policy,
                env={**os.environ, "OPS_SOURCE": bad_sha},
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertNotEqual(res_bad.returncode, 0)
            (policy / ".ops-shard-source").unlink()

            # 4) Unsigned commit is refused BEFORE executing scripts/generate-ops-inventory.py.
            marker = root / "unsigned-executed"
            ops_unsigned, unsigned_sha = self._init_ops_repo(
                root / "unsigned",
                {
                    "scripts/generate-ops-inventory.py": (
                        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n"
                    )
                },
                signed=False,
            )
            (policy / ".ops-shard-source").symlink_to(ops_unsigned, target_is_directory=True)
            res_unsigned = subprocess.run(
                ["bash", "-c", preflight_script],
                cwd=policy,
                env={**os.environ, "OPS_SOURCE": unsigned_sha},
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertNotEqual(res_unsigned.returncode, 0)
            self.assertFalse(marker.exists())
