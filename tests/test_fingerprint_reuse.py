"""Reuse a promoted image only when inputs, recipe, signature and provenance agree."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import input_fingerprint.fingerprint as FP
from input_fingerprint.reuse import builder_prefix, confirmed_builder, plan_reuse

PIN = "@sha256:" + "a" * 64
ENTRY = {
    "service": "svc",
    "group": "g",
    "repo": "onesyue/x",
    "ref": "master",
    "validation": "x",
    "context": ".",
    "dockerfile": "services/svc/Dockerfile",
    "platforms": "linux/amd64",
}
DOCKERFILE = f"FROM python:3.13-slim{PIN}\nCOPY app/ ./app/\n"
BASE_FILES = {
    "services/svc/Dockerfile": DOCKERFILE,
    "services/svc/.dockerignore": "scripts/\n",
    ".dockerignore": "docs/\n*.md\n**/__pycache__/\n",
    "app/main.py": "print(1)\n",
    "docs/guide.md": "doc\n",
    "tests/test_app.py": "def test(): pass\n",
    "README.md": "root readme\n",
    "app/__pycache__/x.pyc": "junk\n",
}
DIGEST = "sha256:" + "c" * 64
BUILDER = "d" * 40
JOB = """  build:
    steps:
      - name: Build & push
        with:
          build-args: |
            VERSION=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
            COMMIT=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
            BUILD_TIME=2020-01-01T00:00:00Z
            EXTRA=kept
"""


class Repo:
    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        self.git("init", "-q", "-b", "master")
        self.git("config", "maintenance.auto", "false")
        self.git("config", "gc.auto", "0")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.path), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, files: dict[str, str]) -> str:
        for rel, body in files.items():
            target = self.path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")
        return self.git("rev-parse", "HEAD")


def _statement(
    digest_hex: str, commit: str, builder_id: str, extra_commit: str | None = None
) -> dict:
    deps = [{"uri": "git+https://example.invalid/src", "digest": {"gitCommit": commit}}]
    if extra_commit is not None:
        deps.append(
            {
                "uri": "git+https://example.invalid/other",
                "digest": {"gitCommit": extra_commit},
            }
        )
    return {
        "subject": [{"name": "pkg:example.invalid/app", "digest": {"sha256": digest_hex}}],
        "predicate": {
            "buildDefinition": {"resolvedDependencies": deps},
            "runDetails": {"builder": {"id": builder_id}},
        },
    }


class ContextAndArgsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Repo()
        self.addCleanup(self.repo.tmp.cleanup)
        self.base = self.repo.commit(dict(BASE_FILES))
        self.git = FP.LocalGit(self.repo.path)

    def fp(self, rev: str) -> dict:
        return FP.compute(self.git, rev, ENTRY)

    def test_context_outside_copy_changes_reuse_and_ignored_files_do_not(self) -> None:
        base = self.fp(self.base)
        recipe = {"fingerprint": "sha256:" + "b" * 64}
        self.assertGreater(base["context_count"], base["file_count"])
        self.assertNotIn("tests/test_app.py", [path for path, _, _ in base["files"]])
        changed = self.fp(self.repo.commit({"tests/test_app.py": "changed\n"}))
        # COPY-scoped compare stays unchanged for non-copied files (release-state contract),
        # while context_tree and plan_reuse detect any non-dockerignored context change.
        self.assertEqual(FP.compare(base, changed), "unchanged")
        self.assertNotEqual(base["context_tree"], changed["context_tree"])
        self.assertEqual(
            plan_reuse(
                force=False,
                head_fp=changed,
                promoted_fp=base,
                head_recipe=recipe,
                promoted_recipe=recipe,
                digest=DIGEST,
                builder=BUILDER,
            )["reason"],
            "inputs",
        )
        ignored = self.fp(self.repo.commit({"docs/guide.md": "changed\n"}))
        self.assertEqual(changed["context_tree"], ignored["context_tree"])
        self.assertEqual(
            plan_reuse(
                force=False,
                head_fp=ignored,
                promoted_fp=changed,
                head_recipe=recipe,
                promoted_recipe=recipe,
                digest=DIGEST,
                builder=BUILDER,
            )["decision"],
            "reuse",
        )

    def test_dead_ignore_file_is_part_of_the_context(self) -> None:
        base = self.fp(self.base)
        head = self.fp(self.repo.commit({"services/svc/.dockerignore": "scripts/\n# edited\n"}))
        self.assertEqual(base["dead_ignore_files"], ["services/svc/.dockerignore"])
        self.assertNotEqual(base["context_tree"], head["context_tree"])

    def test_base_images_are_the_pinned_external_images(self) -> None:
        result = self.fp(self.base)
        self.assertEqual(result["base_images"], result["external_images"])
        self.assertTrue(result["base_images"])
        self.assertTrue(all(image.endswith(PIN) for image in result["base_images"]))

    def test_arg_defaults_and_multi_arg_declarations(self) -> None:
        base = self.fp(self.base)
        pinned = self.repo.commit(
            {
                "services/svc/Dockerfile": f"ARG APP_VERSION=1\nARG TARGETOS TARGETARCH\n{DOCKERFILE}",
            }
        )
        changed = self.fp(pinned)
        self.assertEqual(
            changed["build_args"],
            [["APP_VERSION", "1"], ["TARGETOS", None], ["TARGETARCH", None]],
        )
        self.assertEqual(FP.compare(base, changed), "changed")
        again = self.repo.commit(
            {
                "services/svc/Dockerfile": f"ARG APP_VERSION=2\nARG TARGETOS TARGETARCH\n{DOCKERFILE}",
            }
        )
        self.assertEqual(FP.compare(changed, self.fp(again)), "changed")
        variable = self.repo.commit(
            {
                "services/svc/Dockerfile": f"ARG APP_VERSION=$MISSING\n{DOCKERFILE}",
            }
        )
        self.assertIn("default uses a variable", self.fp(variable)["unknown"])

    def test_revision_is_recorded_but_not_part_of_the_hashed_payload(self) -> None:
        result = self.fp(self.base)
        self.assertEqual(result["revision"], self.base)
        self.assertNotIn(self.base, result["fingerprint"])


class RecipePinTest(unittest.TestCase):
    def test_buildkit_digest_change_in_build_job_invalidates_recipe(self) -> None:
        workflow = (ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
        build = FP.BUILD_JOB.search(workflow)
        assert build is not None, "jobs.build missing"
        pin = re.search(
            r"(?m)^ *driver-opts: image=ghcr\.io/onesyue/buildkit:buildx-stable-1@sha256:([0-9a-f]{64})$",
            build.group(),
        )
        assert pin is not None, "jobs.build needs a literal BuildKit pin for recipe hashing"
        # Change a single digest nibble in jobs.build, leaving the mirror and publish untouched.
        offset = build.start() + pin.start(1)
        nibble = "1" if workflow[offset] == "0" else "0"
        changed = workflow[:offset] + nibble + workflow[offset + 1 :]
        installer = "scripts/install-verified-buildx.sh"
        toolchain = {installer: (ROOT / installer).read_text(encoding="utf-8")}
        self.assertNotEqual(
            FP.recipe(ENTRY, workflow, toolchain)["fingerprint"],
            FP.recipe(ENTRY, changed, toolchain)["fingerprint"],
        )

    def test_identity_values_are_names_only_and_pins_change_the_reuse_recipe(self) -> None:
        entry = json.loads((ROOT / "services.json").read_text(encoding="utf-8"))[0]
        text = (ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
        bare = FP.recipe(entry, text)
        self.assertEqual(FP.recipe(entry, text, toolchain=None)["fingerprint"], bare["fingerprint"])
        job = FP.BUILD_JOB.search(text).group(0)
        classified = FP.static_build_args(job)
        self.assertEqual(
            [row for row in classified if row[0] == "source-identity"],
            [
                ["source-identity", "VERSION"],
                ["source-identity", "COMMIT"],
                ["source-identity", "BUILD_TIME"],
            ],
        )
        self.assertTrue(
            any(row[0] == "expression" and "BUILD_PROFILE" in row[1] for row in classified)
        )
        other = JOB.replace("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "b" * 40).replace(
            "2020-01-01T00:00:00Z", "2021-01-01T00:00:00Z"
        )
        self.assertEqual(FP.static_build_args(JOB), FP.static_build_args(other))
        pin = (ROOT / "scripts/install-verified-buildx.sh").read_text(encoding="utf-8")
        key = "scripts/install-verified-buildx.sh"
        with_pins = FP.recipe(entry, text, toolchain={key: pin})
        self.assertNotIn("unknown", with_pins)
        self.assertNotEqual(with_pins["fingerprint"], bare["fingerprint"])
        changed = FP.recipe(entry, text, toolchain={key: pin + "\n"})
        self.assertNotEqual(changed["fingerprint"], with_pins["fingerprint"])
        self.assertIn("unknown", FP.recipe(entry, text, toolchain={}))
        self.assertIn(
            "unknown", FP.recipe(entry, "  build:\n    runs-on: x\n", toolchain={key: "pin\n"})
        )


class PlanReuseTest(unittest.TestCase):
    def decision(self, **overrides):
        fp = {"fingerprint": "sha256:" + "a" * 64}
        recipe = {"fingerprint": "sha256:" + "b" * 64}
        fields = dict(
            force=False,
            head_fp=fp,
            promoted_fp=dict(fp),
            head_recipe=recipe,
            promoted_recipe=dict(recipe),
            digest=DIGEST,
            builder=BUILDER,
        )
        fields.update(overrides)
        return plan_reuse(**fields)

    def test_match_reuses_and_every_doubt_builds(self) -> None:
        matched = self.decision()
        self.assertEqual(matched["decision"], "reuse")
        self.assertEqual(matched["digest"], DIGEST)
        self.assertEqual(matched["builder"], BUILDER)
        self.assertEqual(self.decision(force=True)["reason"], "force_rebuild")
        unknown = self.decision(head_fp={"unknown": "unpinned"})
        self.assertEqual(unknown["decision"], "build")
        self.assertEqual(unknown["reason"], "unknown")
        self.assertEqual(
            self.decision(promoted_fp={"fingerprint": "sha256:" + "e" * 64})["reason"], "inputs"
        )
        self.assertEqual(
            self.decision(promoted_recipe={"fingerprint": "sha256:" + "f" * 64})["reason"],
            "recipe",
        )
        self.assertEqual(self.decision(digest="sha256:zz")["reason"], "digest")
        self.assertEqual(self.decision(builder="abc")["reason"], "builder")

    def test_confirmed_builder_accepts_one_commit_and_rejects_doubt(self) -> None:
        commit = "a" * 40
        prefix = builder_prefix()
        body = [_statement("c" * 64, commit, prefix + "refs/heads/master")]
        self.assertEqual(confirmed_builder(body, DIGEST), commit)
        raw = _statement("c" * 64, commit, prefix + commit)
        self.assertEqual(confirmed_builder(raw, DIGEST), commit)
        wrapped = {"verificationResult": {"statement": raw}}
        self.assertEqual(confirmed_builder(wrapped, DIGEST), commit)
        with self.assertRaises(FP.Unknown):
            confirmed_builder(_statement("d" * 64, commit, prefix + "refs/heads/master"), DIGEST)
        with self.assertRaises(FP.Unknown):
            confirmed_builder(
                _statement("c" * 64, commit, "https://example.invalid/build.yml@refs/heads/master"),
                DIGEST,
            )
        with self.assertRaises(FP.Unknown):
            confirmed_builder(
                {
                    "subject": [{"digest": {"sha256": "c" * 64}}],
                    "predicate": {
                        "buildDefinition": {"resolvedDependencies": []},
                        "runDetails": {"builder": {"id": prefix + "refs/heads/master"}},
                    },
                },
                DIGEST,
            )
        with self.assertRaises(FP.Unknown):
            confirmed_builder(
                _statement(
                    "c" * 64, commit, prefix + "refs/heads/master", extra_commit="b" * 40
                ),
                DIGEST,
            )


class ReuseCliTest(unittest.TestCase):
    def test_force_rebuild_exits_zero_without_a_policy_checkout(self) -> None:
        repo = Repo()
        self.addCleanup(repo.tmp.cleanup)
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "input-fingerprint.py"),
                "reuse-plan",
                "--repo",
                str(repo.path),
                "--service",
                "svc",
                "--policy",
                str(repo.path),
                "--force-rebuild",
                "true",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["reason"], "force_rebuild")
        usage = subprocess.run(
            [sys.executable, str(SCRIPTS / "input-fingerprint.py"), "reuse-plan"],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(usage.returncode, 2)

    def test_confirm_provenance_cli_matches_the_builder(self) -> None:
        commit = "e" * 40
        payload = json.dumps(
            [
                {
                    "verificationResult": {
                        "statement": _statement(
                            "c" * 64,
                            commit,
                            builder_prefix() + "refs/heads/master",
                        )
                    }
                }
            ]
        )
        command = [
            sys.executable,
            str(SCRIPTS / "input-fingerprint.py"),
            "confirm-provenance",
            "--digest",
            DIGEST,
            "--builder",
            commit,
        ]
        ok = subprocess.run(command, input=payload, check=False, capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        bad = subprocess.run(
            command[:-1] + ["f" * 40], input=payload, check=False, capture_output=True, text=True
        )
        self.assertEqual(bad.returncode, 1)
        broken = subprocess.run(command, input="{", check=False, capture_output=True, text=True)
        self.assertEqual(broken.returncode, 1)


class WorkflowReuseWiringTest(unittest.TestCase):
    def test_build_reuses_only_after_a_verified_match(self) -> None:
        workflow = (ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
        build, publish = workflow.split("\n  build:\n", 1)[1].split("\n  publish:\n", 1)
        force = re.search(
            r"(?m)^      force_rebuild:\n"
            r"        description: .+\n"
            r"        required: true\n"
            r"        type: boolean\n"
            r"        default: false\n",
            workflow,
        )
        self.assertIsNotNone(force)
        for needle in (
            "input-fingerprint.py reuse-plan",
            "input-fingerprint.py confirm-provenance",
            "verify_cosign verify",
            "release_pr.py attestation-args",
            "steps.image_digest.outputs.digest",
            "CANDIDATE_DIGEST: ${{ steps.image_digest.outputs.digest }}",
            '[[ ! "$reason" =~ ^[A-Za-z][A-Za-z0-9_-]{0,79}$ ]]',
        ):
            self.assertIn(needle, build)
        for forbidden in ("input-shadow", "reuse_verification", "shadow-ci", "affected-feedback"):
            self.assertNotIn(forbidden, build)
        self.assertEqual(build.count("if: steps.reuse.outputs.reuse != 'true'"), 8)
        self.assertIn(
            "if: steps.reuse.outputs.reuse != 'true'",
            _step(build, "Build & push"),
        )
        self.assertIn(
            "if: steps.reuse.outputs.reuse != 'true'",
            _step(build, "Generate signed GitHub build provenance"),
        )
        amd64 = _step(build, "Block fixed HIGH/CRITICAL vulnerabilities (linux/amd64)")
        self.assertNotIn("reuse", amd64)
        self.assertIn("steps.image_digest.outputs.digest", amd64)
        self.assertIn("DIGEST: ${{ steps.build.outputs.digest }}", publish)
        self.assertNotIn("steps.image_digest", publish)


def _step(job: str, name: str) -> str:
    marker = f"      - name: {name}\n"
    rest = job[job.index(marker) + len(marker) :]
    nxt = rest.find("\n      - ")
    return rest if nxt < 0 else rest[:nxt]


if __name__ == "__main__":
    unittest.main()
