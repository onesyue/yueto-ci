"""P2/P3 shadow analysis: input fingerprints and verification-evidence probe.

Three things are pinned here:

* the fingerprint is *exactly* the BuildKit input set -- changes outside it
  are unchanged, changes inside it (content, mode, ignore file, Dockerfile)
  are changed, and anything unprovable is unknown, never unchanged;
* the evidence probe's identity checks each reject on their own;
* retired diagnostic jobs cannot return as release dependencies or bypasses.
  Feedback CLI tests still exercise the retained manual diagnostic consumer.

Every positive assertion is paired with a mutation that must turn it red.
"""

from __future__ import annotations

import base64
import copy
import datetime as dt
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "build.yml"


def load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def load_fingerprint():
    scripts = str(ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import input_fingerprint.fingerprint as module
    return module


FP = load_fingerprint()
EV = load("verification_evidence", "verification-evidence.py")

ENTRY = {
    "service": "svc", "group": "g", "repo": "onesyue/x", "ref": "master",
    "validation": "x", "context": ".", "dockerfile": "services/svc/Dockerfile",
    "platforms": "linux/amd64",
}
PIN = "@sha256:" + "a" * 64
DOCKERFILE = f"""# syntax=docker/dockerfile:1
FROM python:3.13-slim{PIN} AS build
COPY --from=ghcr.io/astral-sh/uv:0.1{PIN} /uv /bin/
COPY pyproject.toml uv.lock ./
FROM python:3.13-slim{PIN}
# a comment between instructions
COPY --from=build /opt/venv /opt/venv
COPY --chown=65532:65532 app/ ./app/
COPY --chown=65532:65532 \\
     scripts/ ./scripts/
RUN --mount=type=cache,target=/root/.cache true
"""


class Repo:
    """A throwaway git repository with a helper to commit a file map."""

    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        self.git("init", "-q", "-b", "master")
        # A disposable fixture must not start maintenance beyond its owner lifetime.
        self.git("config", "maintenance.auto", "false")
        self.git("config", "gc.auto", "0")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.path), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, files: dict[str, str | None], mode: dict[str, str] | None = None) -> str:
        for rel, body in files.items():
            target = self.path / rel
            if body is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body)
        for rel, bits in (mode or {}).items():
            os.chmod(self.path / rel, int(bits, 8))
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")
        return self.git("rev-parse", "HEAD")


BASE_FILES = {
    "services/svc/Dockerfile": DOCKERFILE,
    # Dead: BuildKit never reads a plain .dockerignore beside a -f Dockerfile.
    "services/svc/.dockerignore": "scripts/\n",
    ".dockerignore": "docs/\n*.md\n**/__pycache__/\n",
    "pyproject.toml": "[project]\n",
    "uv.lock": "lock\n",
    "app/main.py": "print(1)\n",
    "app/README.md": "nested md is NOT matched by a root-only *.md\n",
    "app/__pycache__/x.pyc": "junk\n",
    "scripts/deploy.sh": "echo deploy\n",
    "docs/guide.md": "doc\n",
    "tests/test_app.py": "def test(): pass\n",
    "README.md": "root readme\n",
}


class IgnoreSemanticsTest(unittest.TestCase):
    """moby/patternmatcher semantics, the parts our repos actually rely on."""

    def test_root_anchoring_double_star_and_negation(self) -> None:
        rules = FP.IgnoreRules.parse(
            "# comment\n*.md\n**/*_test.go\ndocs/\n/build\ntest/*\n!test/frontend/\n"
        )
        cases = {
            "README.md": True, "app/README.md": False,           # *.md is root-only
            "a/b/x_test.go": True, "x_test.go": True, "x.go": False,
            "docs/a/b.txt": True, "sub/docs/a.txt": False,
            "build": True, "build/x": True, "web/build": False,
            "test/unit/a.go": True, "test/frontend/a.ts": False,
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(rules.ignored(path), expected)

    def test_negation_is_order_sensitive(self) -> None:
        self.assertFalse(FP.IgnoreRules.parse("a/*\n!a/keep\n").ignored("a/keep"))
        self.assertTrue(FP.IgnoreRules.parse("!a/keep\na/*\n").ignored("a/keep"))


class DockerfileParserTest(unittest.TestCase):
    def test_sources_stages_and_caveats(self) -> None:
        facts = FP.parse_dockerfile(DOCKERFILE)
        self.assertEqual(facts.problems, [])
        self.assertEqual(sorted(facts.sources), ["app", "pyproject.toml", "scripts", "uv.lock"])
        self.assertEqual(len(facts.external_images), 3)
        self.assertTrue(any("floating Dockerfile frontend" in c for c in facts.caveats))

    def test_unprovable_constructs_are_problems(self) -> None:
        cases = {
            "FROM python:3.13-slim\n": "not digest-pinned",
            f"FROM a{PIN}\nCOPY $APP/ /app\n": "uses a variable",
            f"FROM a{PIN}\nCOPY --exclude=*.md . /app\n": "--exclude",
            f"FROM a{PIN}\nADD https://example.invalid/x.tgz /x\n": "without checksum",
            f"FROM a{PIN}\nCOPY --from=ghcr.io/x/y:1 /a /a\n": "not digest-pinned",
            f"FROM a{PIN}\nRUN --mount=type=secret,id=t true\n": "secret mount",
            "FROM ${BASE}\n": "build arg",
        }
        for text, needle in cases.items():
            with self.subTest(text=text):
                facts = FP.parse_dockerfile(text)
                self.assertTrue(any(needle in p for p in facts.problems), facts.problems)

    def test_bind_mount_json_form_and_heredoc(self) -> None:
        facts = FP.parse_dockerfile(
            f"FROM a{PIN} AS s\n"
            'COPY ["web/a b.txt", "/x"]\n'
            "RUN --mount=type=bind,source=tools,target=/t make\n"
            "RUN --mount=type=bind,from=s,source=/o,target=/o true\n"
            "RUN <<EOF\nCOPY smuggled /nope\nEOF\n"
            "ADD --checksum=sha256:00 https://example.invalid/x /x\n"
        )
        self.assertEqual(facts.problems, [])
        self.assertEqual(sorted(facts.sources), ["tools", "web/a b.txt"])


class FingerprintTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Repo()
        self.addCleanup(self.repo.tmp.cleanup)
        self.base = self.repo.commit(dict(BASE_FILES))
        self.git = FP.LocalGit(self.repo.path)

    def fp(self, rev: str) -> dict:
        return FP.compute(self.git, rev, ENTRY)

    def state(self, files: dict, mode: dict | None = None) -> str:
        head = self.repo.commit(files, mode)
        return FP.compare(self.fp(self.base), self.fp(head))

    def test_deterministic_and_reports_the_dead_ignore_file(self) -> None:
        a, b = self.fp(self.base), self.fp(self.base)
        self.assertEqual(a["fingerprint"], b["fingerprint"])
        self.assertEqual(a["ignore_file"], ".dockerignore")
        self.assertEqual(a["dead_ignore_files"], ["services/svc/.dockerignore"])
        paths = [p for p, _, _ in a["files"]]
        # The dead file's `scripts/` exclusion is NOT applied.
        self.assertIn("scripts/deploy.sh", paths)
        self.assertIn("app/README.md", paths)
        self.assertNotIn("app/__pycache__/x.pyc", paths)
        self.assertNotIn("docs/guide.md", paths)

    def test_changes_outside_the_input_set_are_unchanged(self) -> None:
        for files in (
            {"docs/guide.md": "changed\n"},
            {"tests/test_app.py": "changed\n"},
            {"README.md": "changed\n"},
            {"app/__pycache__/x.pyc": "changed\n"},
            {"brand-new/untouched.txt": "x\n"},
        ):
            with self.subTest(files=files):
                self.assertEqual(self.state(files), "unchanged")

    def test_changes_inside_the_input_set_are_changed(self) -> None:
        for files, mode in (
            ({"app/main.py": "print(2)\n"}, None),
            ({"app/new.py": "x\n"}, None),
            ({"scripts/deploy.sh": None}, None),
            ({"app/README.md": "embedded docs count\n"}, None),
            ({"uv.lock": "lock2\n"}, None),
            ({"services/svc/Dockerfile": DOCKERFILE + "# trailing\n"}, None),
            ({".dockerignore": "docs/\n"}, None),
            ({}, {"app/main.py": "755"}),
            ({"x/.gitattributes": "* -text\n"}, None),
        ):
            with self.subTest(files=files, mode=mode):
                self.base = self.repo.git("rev-parse", "HEAD")
                self.assertEqual(self.state(files, mode), "changed")

    def test_dockerfile_specific_ignore_file_wins(self) -> None:
        head = self.repo.commit({"services/svc/Dockerfile.dockerignore": "scripts/\n"})
        result = self.fp(head)
        self.assertEqual(result["ignore_file"], "services/svc/Dockerfile.dockerignore")
        self.assertNotIn("scripts/deploy.sh", [p for p, _, _ in result["files"]])
        # With it in effect, a scripts/ change no longer touches this image.
        after = self.repo.commit({"scripts/deploy.sh": "echo v2\n"})
        self.assertEqual(FP.compare(result, self.fp(after)), "unchanged")

    def test_unknown_never_reads_as_unchanged(self) -> None:
        bad = self.repo.commit({"services/svc/Dockerfile": "FROM python:3.13-slim\nCOPY . .\n"})
        result = self.fp(bad)
        self.assertIn("not digest-pinned", result["unknown"])
        self.assertEqual(FP.compare(result, result), "unknown")
        self.assertEqual(FP.verdict("unknown", "unchanged"), "would-build (unknown)")
        self.assertEqual(FP.verdict("unchanged", "unknown"), "would-build (unknown)")
        self.assertEqual(FP.verdict("unchanged", "unchanged"), "would-skip")
        filt = self.repo.commit({"services/svc/Dockerfile": DOCKERFILE, "lfs/.gitattributes": "*.bin filter=lfs\n"})
        self.assertIn("checkout filter", self.fp(filt)["unknown"])

    def test_empty_selection_hits_the_scan_floor(self) -> None:
        head = self.repo.commit({"services/svc/Dockerfile": f"FROM a{PIN}\nCOPY nothing-here /x\n"})
        self.assertIn("scan floor", self.fp(head)["unknown"])

    def test_github_api_tree_source_gives_the_same_fingerprint(self) -> None:
        git = self.git

        class FakeApi(FP.GitHubTree):
            def _get(self, path: str) -> dict:
                if path.startswith("git/trees/"):
                    rev = path.split("/")[2].split("?")[0]
                    return {"truncated": False, "tree": [
                        {"path": p, "mode": m, "type": t, "sha": o}
                        for p, (m, t, o) in git.entries(rev).items()
                    ]}
                if path.startswith("git/blobs/"):
                    oid = path.rsplit("/", 1)[1]
                    return {"encoding": "base64", "content": base64.b64encode(git.blob(oid)).decode()}
                raise AssertionError(path)

        api = FakeApi("onesyue/x", "token")
        self.assertEqual(FP.compute(api, self.base, ENTRY)["fingerprint"], self.fp(self.base)["fingerprint"])

        class Truncated(FakeApi):
            def _get(self, path: str) -> dict:
                body = super()._get(path)
                if path.startswith("git/trees/"):
                    body["truncated"] = True
                return body

        self.assertIn("truncated", FP.compute(Truncated("onesyue/x", "t"), self.base, ENTRY)["unknown"])

    def test_mutations_of_the_matcher_are_caught(self) -> None:
        """Deletion mutations: each must break one of the assertions above."""
        original_selected, original_ignored = FP.selected, FP.IgnoreRules.ignored
        try:
            FP.selected = lambda path, sources: True          # everything is input
            self.base = self.repo.git("rev-parse", "HEAD")
            self.assertEqual(self.state({"tests/test_app.py": "mut\n"}), "changed")
            FP.selected = original_selected
            FP.IgnoreRules.ignored = lambda self, path: False  # ignore file dropped
            self.base = self.repo.git("rev-parse", "HEAD")
            self.assertEqual(self.state({"docs/guide.md": "mut\n"}), "unchanged")  # outside COPY anyway
            self.base = self.repo.git("rev-parse", "HEAD")
            self.assertEqual(self.state({"app/__pycache__/x.pyc": "mut\n"}), "changed")
        finally:
            FP.selected, FP.IgnoreRules.ignored = original_selected, original_ignored


class RecipeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = WORKFLOW.read_text(encoding="utf-8")
        self.services = json.loads((ROOT / "services.json").read_text(encoding="utf-8"))

    def test_recipe_tracks_the_build_job_only(self) -> None:
        entry = self.services[0]
        base = FP.recipe(entry, self.text)["fingerprint"]
        in_build = self.text.replace("provenance: mode=max", "provenance: mode=min", 1)
        self.assertNotEqual(FP.recipe(entry, in_build)["fingerprint"], base)
        in_plan = self.text.replace("timeout-minutes: 10", "timeout-minutes: 11", 1)
        self.assertEqual(FP.recipe(entry, in_plan)["fingerprint"], base)
        self.assertEqual(FP.recipe({**entry, "ref": "0" * 40}, self.text)["fingerprint"], base)
        self.assertNotEqual(FP.recipe({**entry, "platforms": "linux/arm64"}, self.text)["fingerprint"], base)
        self.assertIn("unknown", FP.recipe(entry, self.text.replace("\n  build:\n", "\n  built:\n")))

    def test_build_job_slice_is_stable_when_build_is_last_or_followed(self) -> None:
        entry = self.services[0]
        base = FP.recipe(entry, self.text)["fingerprint"]
        build_slice = FP.BUILD_JOB.search(self.text).group(0)
        self.assertNotIn("\n  publish:", build_slice)
        self.assertIn("\n  publish:\n", self.text)
        self.assertEqual(
            FP.recipe(entry, self.text.split("\n  publish:\n", 1)[0])["fingerprint"],
            base,
        )
        followed = self.text.rstrip("\n") + "\n\n  later-job:\n    runs-on: x\n"
        self.assertEqual(FP.recipe(entry, followed)["fingerprint"], base)


class ShadowWiringTest(unittest.TestCase):
    """Retired diagnostics must not become release prerequisites or bypasses."""

    def assert_release_wiring(self, text):
        for retired in ("input-shadow", "affected-feedback", "reuse_verification",
                        "scripts/verification-evidence.py probe", "shadow-ci"):
            self.assertNotIn(retired, text)
        self.assertNotIn("needs.validate.result == 'skipped'", text)
        self.assertIn("    needs: [plan, validate, freshness, ops-service-selection]\n", text)

    def test_diagnostics_retired_and_full_validation_required(self):
        self.assert_release_wiring(WORKFLOW.read_text())

    def test_reintroduced_diagnostic_dependency_or_skip_is_rejected(self):
        text = WORKFLOW.read_text()
        for injected in ("    needs: input-shadow", "    env: {SKIP: affected-feedback}",
                         "    env: {reuse_verification: true}",
                         "    if: needs.validate.result == 'skipped'"):
            with self.subTest(injected=injected):
                changed = text.replace("  validate:\n", "  validate:\n" + injected + "\n")
                self.assertNotEqual(changed, text)
                with self.assertRaises(AssertionError):
                    self.assert_release_wiring(changed)


class AffectedFeedbackTest(unittest.TestCase):
    """Actual committed-tree/CLI consumers, with no live API or test collection."""

    def setUp(self):
        self.repo = Repo()
        self.addCleanup(self.repo.tmp.cleanup)
        self.base = self.repo.commit({
            **BASE_FILES, "tests/test_removed.py": "old\n",
            "tests/test_rename.py": "rename\n", "tests/test_mode.py": "mode\n",
            "tests/test_schema_contract_receipt_20261020.py": "native\n",
        })
        self.head = self.repo.commit({
            "tests/test_app.py": "changed\n", "tests/test_added.py": "new\n",
            "tests/test_removed.py": None, "tests/test_rename.py": None,
            "tests/test_renamed.py": "rename\n", "tests/conftest.py": "fixture\n",
            "tests/helpers/io.py": "helper\n", "generated/schema.json": "{}\n",
            "scripts/generate.py": "generate\n", "uv.lock": "new lock\n",
            ".python-version": "3.13\n", "app/main.py": "runtime\n",
            "unknown.input": "unknown\n",
            "tests/test_schema_contract_receipt_20261020.py": "new native\n",
        }, mode={"tests/test_mode.py": "755"})
        (self.repo.path / "tests/test_link.py").symlink_to("test_app.py")
        self.repo.git("add", "tests/test_link.py")
        self.repo.git("update-index", "--add", "--cacheinfo", f"160000,{self.base},vendor/submodule")
        self.repo.git("commit", "-qm", "special modes")
        self.head = self.repo.git("rev-parse", "HEAD")
        self.matrix = [{"service": service, "repo": "onesyue/yueops", "ref": self.head,
                        "validation": "yueops"}
                       for service in ("yueops-web", "checkin-api", "yue-bot")]
        self.validators = [{"validation": "yueops", "repo": "onesyue/yueops",
                            "ref": self.head, "ops_role": role}
                           for role in ("reference", "native", "ordinary-000", "serial")]
        self.context = {"policy_commit": "a" * 40, "run_id": "123", "run_attempt": "1"}

    def manifest(self, source=None, **overrides):
        args = {"source": source or FP.LocalGit(self.repo.path), "base": self.base,
                "matrix": self.matrix, "validators": self.validators, "context": self.context}
        args.update(overrides)
        return FP.feedback_manifest(**args)

    def assert_complete(self, value):
        FP.validate_feedback_manifest(value)
        self.assertEqual(value["status"], "COMPLETE")
        # Git's independent raw diff is the oracle, not the selector's helper.
        expected = self.repo.git("diff", "--no-renames", "--name-only", self.base, self.head).splitlines()
        self.assertEqual([c["path"] for c in value["changed_paths"]], expected)
        self.assertGreater(len(expected), 8)
        self.assertEqual([o["id"] for o in value["selected_obligations"]],
                         ["pytest-module:tests/test_app.py", "pytest-module:tests/test_mode.py"])
        self.assertEqual(value["full_validation_obligations"], [
            "validate-yueops-native", "validate-yueops-ordinary-000",
            "validate-yueops-reference", "validate-yueops-serial"])
        self.assertEqual({r["path"] for r in value["fallback"]["reasons"]}, set(expected))
        self.assertFalse(value["release_admission"])
        self.assertTrue(value["preliminary"])

    def remote(self):
        local = FP.LocalGit(self.repo.path)
        remote = FP.GitHubTree("onesyue/yueops", "fixture-not-a-token")

        def get(path):
            if path.startswith("commits/"):
                return {"sha": local.resolve(path.split("/", 1)[1])}
            revision = path.split("/")[2].split("?")[0]
            return {"truncated": False, "tree": [
                {"path": name, "mode": mode, "type": kind, "sha": oid}
                for name, (mode, kind, oid) in local.entries(revision).items()]}
        remote._get = get
        return remote

    def test_complete_raw_changes_local_remote_and_special_modes(self):
        local = self.manifest()
        self.assert_complete(local)
        self.assertEqual(local, self.manifest(self.remote()))
        changes = {c["path"]: c for c in local["changed_paths"]}
        self.assertEqual(changes["tests/test_link.py"]["after"]["mode"], "120000")
        self.assertEqual(changes["vendor/submodule"]["after"]["kind"], "commit")
        self.assertEqual(changes["tests/test_mode.py"]["before"]["mode"], "100644")
        self.assertEqual(changes["tests/test_mode.py"]["after"]["mode"], "100755")
        self.assertEqual(changes["tests/test_rename.py"]["operation"], "delete")
        self.assertEqual(changes["tests/test_renamed.py"]["operation"], "add")
        self.assertEqual(local["inputs"]["base"], self.base)
        self.assertEqual(local["inputs"]["head"], self.head)
        self.assertEqual(local["inputs"]["policy_commit"], "a" * 40)


    def test_split_reference_roles_pass_and_an_unknown_suffix_does_not(self):
        roles = ("reference-ordinary-000", "reference-serial", "native",
                 "ordinary-000", "serial")
        value = self.manifest(validators=[
            {"validation": "yueops", "repo": "onesyue/yueops", "ref": self.head, "ops_role": role}
            for role in roles])
        FP.validate_feedback_manifest(value)
        self.assertEqual(value["status"], "COMPLETE")
        self.assertIn("validate-yueops-reference-ordinary-000", value["full_validation_obligations"])
        self.assertNotIn("validate-yueops-reference", value["full_validation_obligations"])
        bad = [dict(row) for row in self.validators]
        bad[0] = {**bad[0], "ops_role": "reference-other"}
        rejected = self.manifest(validators=bad)
        FP.validate_feedback_manifest(rejected)
        self.assertEqual(rejected["status"], "UNKNOWN")
        self.assertIn("invalid Ops validator role", rejected["fallback"]["reasons"][0])

    def test_dirty_bytes_are_not_source_and_equal_tree_grants_no_waiver(self):
        before = self.manifest()
        (self.repo.path / "tests/test_app.py").write_text("uncommitted\n")
        (self.repo.path / "tests/test_untracked.py").write_text("untracked\n")
        self.assertEqual(before, self.manifest())
        same = self.manifest(base=self.head)
        self.assertEqual(same["changed_paths"], [])
        self.assertEqual(same["changed_count"], 0)
        self.assertEqual(same["fallback"]["scope"], "full-gate")
        self.assertFalse(same["release_admission"])

    def test_invalid_identity_and_missing_objects_are_unknown(self):
        bad = []
        for base in ("", "master", self.base[:12], "f" * 40):
            bad.append({"base": base})
        for key, value in (("repo", "other/yueops"), ("ref", "master"),
                           ("ref", "f" * 40), ("service", "unsupported")):
            rows = copy.deepcopy(self.matrix)
            rows[0][key] = value
            bad.append({"matrix": rows})
        bad.extend([{"matrix": self.matrix + [self.matrix[0]]},
                    {"matrix": []}, {"validators": []},
                    {"validators": self.validators + [self.validators[0]]},
                    {"validators": [{**self.validators[0], "ops_role": "unexpected"}]},
                    {"validators": [{**self.validators[0], "ref": "f" * 40}]},
                    {"matrix": None}, {"validators": [{}]}])
        for key, value in (("policy_commit", "master"), ("run_id", "0"), ("run_attempt", "")):
            bad.append({"context": {**self.context, key: value}})
        for fields in bad:
            with self.subTest(fields=fields):
                result = self.manifest(**fields)
                FP.validate_feedback_manifest(result)
                self.assertEqual(result["status"], "UNKNOWN")
                self.assertIsNone(result["changed_count"])
                self.assertIsNone(result["changed_paths"])
                self.assertEqual(result["selected_obligations"], [])
                self.assertTrue(result["fallback"]["reasons"])

    def test_no_ops_is_not_applicable_and_keeps_all_other_obligations(self):
        result = self.manifest(matrix=[{"validation": "yueboard"}],
                               validators=[{"validation": "yueboard"}])
        FP.validate_feedback_manifest(result)
        self.assertEqual(result["status"], "NOT_APPLICABLE")
        self.assertEqual(result["full_validation_obligations"], ["validate-yueboard"])
        self.assertIsNone(result["changed_paths"])

    def test_truncated_malformed_and_unavailable_remote_never_mean_unchanged(self):
        objects = [
            {"truncated": True, "tree": []}, {"truncated": False},
            {"truncated": False, "tree": {}}, {"truncated": False, "tree": [None]},
            {"truncated": False, "tree": [{"type": "unexpected"}]},
            {"truncated": False, "tree": [{"path": "../bad", "mode": "100644",
                                         "type": "blob", "sha": "a" * 40}]},
            {"truncated": False, "tree": [{"path": "bad", "mode": "100644",
                                         "type": "blob", "sha": "short"}]},
        ]
        duplicate = {"path": "same", "mode": "100644", "type": "blob", "sha": "a" * 40}
        objects.append({"truncated": False, "tree": [duplicate, duplicate]})
        for body in objects + [FP.http.client.IncompleteRead(b"partial", 100),
                               FP.Unknown("sensitive URL and response body")]:
            with self.subTest(body=type(body).__name__):
                source = self.remote()
                original = source._get

                def get(path, original=original, body=body):
                    if path.startswith("commits/"):
                        return original(path)
                    if isinstance(body, Exception):
                        raise body
                    return body
                source._get = get
                result = self.manifest(source)
                FP.validate_feedback_manifest(result)
                self.assertEqual(result["status"], "UNKNOWN")
                self.assertIsNone(result["changed_paths"])
                self.assertNotIn("sensitive", json.dumps(result))

    def test_real_cli_persists_complete_unknown_and_refuses_overwrite(self):
        output = self.repo.path / "feedback.json"
        command = [sys.executable, str(ROOT / "scripts/input-fingerprint.py"), "feedback",
                   "--repo", str(self.repo.path), "--base", self.base,
                   "--matrix", json.dumps(self.matrix),
                   "--validation-matrix", json.dumps(self.validators),
                   "--policy-commit", self.context["policy_commit"],
                   "--run-id", "123", "--run-attempt", "1", "--output", str(output)]
        run = subprocess.run(command, capture_output=True, text=True, check=False)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assert_complete(json.loads(output.read_text()))
        original = output.read_bytes()
        self.assertNotEqual(subprocess.run(command, capture_output=True, check=False).returncode, 0)
        self.assertEqual(output.read_bytes(), original)
        output.unlink()
        command[command.index("--matrix") + 1] = "{"
        run = subprocess.run(command, capture_output=True, text=True, check=False)
        self.assertEqual(run.returncode, 3, run.stderr)
        value = json.loads(output.read_text())
        FP.validate_feedback_manifest(value)
        self.assertEqual(value["status"], "UNKNOWN")
        output.unlink()
        command[command.index("--output") + 1] = str(self.repo.path / "missing/out.json")
        self.assertNotEqual(subprocess.run(command, capture_output=True, check=False).returncode, 0)
        self.assertFalse(output.exists())

    def test_removed_mapping_truncated_and_image_only_inventory_are_detected(self):
        self.assert_complete(self.manifest())
        original = FP._feedback_changes
        with mock.patch.object(FP, "_feedback_changes",
                               side_effect=lambda a, b: original(a, b)[:8]), \
                self.assertRaises(AssertionError):
            self.assert_complete(self.manifest())
        policy = FP._feedback_policy("pytest-shards.py")
        original_loader = FP._feedback_policy
        with mock.patch.object(policy, "safe_module", return_value=False), \
                mock.patch.object(FP, "_feedback_policy", side_effect=lambda name:
                                  policy if name == "pytest-shards.py" else original_loader(name)), \
                self.assertRaises(AssertionError):
            self.assert_complete(self.manifest())
        original_tree = FP._feedback_tree
        with mock.patch.object(FP, "_feedback_tree", side_effect=lambda s, r: {
                p: v for p, v in original_tree(s, r).items() if not p.startswith("tests/")}), \
                self.assertRaises(AssertionError):
            self.assert_complete(self.manifest())

    def test_missing_fallback_omission_and_digest_corruption_reject(self):
        value = self.manifest()
        for mutation in ("fallback", "omit", "digest", "reuse"):
            with self.subTest(mutation=mutation):
                bad = copy.deepcopy(value)
                if mutation == "fallback":
                    bad["fallback"]["reasons"] = []
                elif mutation == "omit":
                    bad["changed_paths"].pop()
                elif mutation == "reuse":
                    bad["release_admission"] = True
                else:
                    bad["manifest_sha256"] = "sha256:" + "0" * 64
                if mutation != "digest":
                    bad.pop("manifest_sha256")
                    bad["manifest_sha256"] = FP._digest(bad)
                with self.assertRaises(FP.Unknown):
                    FP.validate_feedback_manifest(bad)



BINDING = "a" * 64 + ":" + "b" * 64
PLAN_LOG = """2026-09-24T01:00:00.1Z ##[group]Runner Image
2026-09-24T01:00:00.2Z Image: ubuntu-24.04
2026-09-24T01:00:00.3Z Version: 20260907.300.1
2026-09-24T01:00:01.0Z env:
2026-09-24T01:00:01.1Z   SERVICE: yueops
2026-09-24T01:00:01.2Z   REF_OVERRIDE: {ref}
2026-09-24T01:00:01.3Z   EVENT_NAME: workflow_dispatch
2026-09-24T01:00:01.4Z   VALIDATION_IDENTITY: """ + BINDING + "\n"


class EvidenceProbeTest(unittest.TestCase):
    NOW = dt.datetime(2026, 9, 24, 3, 0, tzinfo=dt.timezone.utc)
    REF = "b" * 40

    def setUp(self):
        self.current = {"repository": "onesyue/yueto-ci", "run_id": 99, "head_sha": "c" * 40,
                        "default_branch": "master", "service": "yueops", "ref": self.REF,
                        "validation_jobs": ["validate-yueops", "select-yue-bot"], "binding": BINDING,
                        "image_version": "20260907.300.1", "enabled": True}
        self.run = {"id": 7, "head_repository": {"full_name": "onesyue/yueto-ci"},
                    "path": EV.WORKFLOW_PATH, "event": "workflow_dispatch", "head_branch": "master",
                    "head_sha": "c" * 40, "status": "completed", "conclusion": "success",
                    "created_at": "2026-09-24T01:00:00Z", "run_attempt": 1,
                    "display_title": f"Build & publish images yueops {self.REF} [nonce:{'0' * 32}]"}
        self.compare = None
        self.jobs = [dict(name=name, conclusion="success", status="completed", run_attempt=1,
                          labels=["ubuntu-24.04"], runner_group_name="GitHub Actions", id=i)
                     for i, name in enumerate(["plan", "validate-yueops", "select-yue-bot", "validation-evidence"])]
        self.log = PLAN_LOG.format(ref=self.REF)
        self.artifacts = [{"name": "ops-selection-7-1-yue-bot", "expired": False}]

    def get(self, path, raw=False, limit=None):
        if path.startswith("actions/workflows/"):
            return {"workflow_runs": [self.run]}
        if path == "actions/runs/7/artifacts?per_page=100":
            return {"artifacts": self.artifacts, "total_count": len(self.artifacts)}
        if path.startswith("compare/"):
            self.assertEqual(path, f"compare/{self.run['head_sha']}...{self.current['head_sha']}")
            if self.compare is None:
                raise OSError("unexpected compare")
            return self.compare
        if path == "actions/runs/7/attempts/1/jobs?per_page=100":
            return {"jobs": self.jobs, "total_count": len(self.jobs)}
        self.assertTrue(raw)
        return self.log

    def decide(self):
        return EV.reusable_run(self.current, self, self.NOW)

    def test_match_and_each_single_mismatch(self):
        self.assertEqual(self.decide(), self.run)
        for key, value in (("ref", "e" * 40), ("image_version", "unknown"),
                           ("binding", "c" * 64 + BINDING[64:]), ("binding", BINDING[:65] + "c" * 64),
                           ("enabled", False), ("service", "yueboard"), ("ref", "master"),
                           ("binding", ""), ("image_version", ""), ("validation_jobs", [])):
            with self.subTest(key=key, value=value), mock.patch.dict(self.current, {key: value}):
                self.assertIsNone(self.decide())

    def test_only_original_green_hosted_jobs_from_a_recent_trusted_run(self):
        for key, value in (("head_repository", {"full_name": "example/fork"}), ("path", "other.yml"),
                           ("head_sha", None), ("head_sha", "C" * 40),
                           ("display_title", f"Build & publish images yueops {'e' * 40}"),
                           ("display_title", f"Build & publish images yueboard {self.REF}"),
                           ("event", "push"), ("head_branch", "feature"), ("status", "in_progress"),
                           ("created_at", "2026-09-22T01:00:00Z"), ("id", 99), ("conclusion", "failure")):
            with self.subTest(key=key), mock.patch.dict(self.run, {key: value}):
                self.assertIsNone(self.decide())
        for job in self.jobs:
            for key, value in (("conclusion", "skipped"), ("conclusion", "failure"),
                               ("labels", ["self-hosted"]), ("runner_group_name", "other"),
                               ("run_attempt", 2), ("name", "absent")):
                with self.subTest(job=job["name"], key=key), mock.patch.dict(job, {key: value}):
                    self.assertIsNone(self.decide())
        with mock.patch.object(self, "jobs", self.jobs + [self.jobs[0]]):
            self.assertIsNone(self.decide())
        for key in ("REF_OVERRIDE", "VALIDATION_IDENTITY"):
            with mock.patch.object(self, "log", self.log + next(line for line in self.log.splitlines() if key in line)):
                self.assertIsNone(self.decide())

    def test_rerun_attempt_without_its_own_selection_artifact_is_not_reused(self):
        # 2026-12-26 runs 51933285852 (attempt 2) -> 51937754134: carried-over
        # select-* jobs kept attempt-1 artifact names; publish could not download them.
        self.assertEqual(self.decide(), self.run)
        for artifacts in ([{"name": "ops-selection-7-0-yue-bot", "expired": False}],
                          [{"name": "ops-selection-7-1-yue-bot", "expired": True}],
                          [{"name": "ops-selection-7-1-checkin-api", "expired": False}],
                          []):
            with self.subTest(artifacts=artifacts), mock.patch.object(self, "artifacts", artifacts):
                self.assertIsNone(self.decide())

    def release_only(self, files=("scripts/release_pr.py",)):
        return {"status": "ahead", "ahead_by": 1, "behind_by": 0, "total_commits": 1,
                "commits": [{"sha": "d" * 40}], "files": [{"filename": f, "status": "modified"} for f in files]}

    def test_release_only_policy_descendant_reuses_the_premerge(self):
        # 11-28: premerge 46140696890 ran on yueto-ci 9ebce91c; a release_pr.py-only
        # merge (926b47c) landed before the ship of the same yueops SHA, and the
        # ship re-ran all 40 validation jobs.
        self.current["head_sha"] = "d" * 40
        for paths in (
            ("scripts/release_pr.py", "tests/test_release_pr.py"),
            ("README.md", "AGENTS.md", "docs/contract-facts.md"),
            (
                ".github/workflows/weekly-vuln-sbom.yml",
                "scripts/install-verified-uv.sh",
                "requirements-audit.txt",
            ),
            (".github/workflows/alert-chain-deadman.yml", "deadman/canonical/yueops-producer.json"),
            (
                ".quality/complexity-baseline.json",
                "scripts/complexity-ratchet.py",
                "scripts/install-verified-deadcode.sh",
            ),
            ("scripts/actions-retention.py", "scripts/ghcr-retention.py"),
            (
                "scripts/check_step_timeouts.py",
                "scripts/ci-failure-clusters.py",
                "scripts/merge-hygiene-audit.py",
            ),
            (
                "scripts/check-policy.sh",
                "scripts/run-policy-tests.py",
                "scripts/run-policy-docker.sh",
                "scripts/ci_check_hosted.py",
                "scripts/verify-selected-toolchain.sh",
                "scripts/gate_timing.py",
                "scripts/check_flag_manifest.py",
            ),
            (
                "scripts/plan-rescan-targets.py",
                "scripts/scan-yueto-ci-gitleaks.sh",
                ".github/dependabot.yml",
                ".gitleaks.toml",
                ".gitleaksignore",
                "requirements-policy.txt",
                "requirements-quality.txt",
                "scripts/client_matrix/runner.py",
                "scripts/find-dispatched-workflow-run.py",
                "scripts/flake-ledger.py",
                "scripts/input_fingerprint/test_dockerfile_boundaries.py",
                "scripts/native_node_contract/test_contract_boundaries.py",
            ),
        ):
            with self.subTest(paths=paths):
                self.compare = self.release_only(paths)
                self.assertEqual(self.decide(), self.run)

    def test_policy_change_that_validation_reads_forces_full_validation(self):
        self.current["head_sha"] = "d" * 40
        unsafe = (
            self.release_only(("scripts/release_pr.py", "scripts/verification-evidence.py")),
            self.release_only((EV.WORKFLOW_PATH,)),
            self.release_only(("scripts/ops-service-scope.py",)),
            self.release_only(()),
            self.release_only(("scripts/release_pr.py",) * EV.EVIDENCE_COMPARE_FILE_LIMIT),
            self.release_only() | {"status": "diverged"},
            self.release_only() | {"status": "behind"},
            self.release_only() | {"status": "identical"},
            self.release_only() | {"behind_by": 1},
            self.release_only() | {"total_commits": 251},
            self.release_only() | {"files": None},
            self.release_only() | {"files": [{"filename": "scripts/release_pr.py", "status": "renamed",
                                              "previous_filename": "scripts/ops-service-scope.py"}]},
        )
        for compare in unsafe:
            with self.subTest(compare=compare), mock.patch.object(self, "compare", compare):
                self.assertIsNone(self.decide())
        with mock.patch.object(self, "compare", None), self.assertRaises(OSError):  # compare API error
            self.decide()

    def test_same_commit_needs_no_compare_and_is_tried_first(self):
        older = dict(self.run, id=6, head_sha="a" * 40)
        seen = []

        def get(path, raw=False, limit=None):
            if path.startswith("actions/workflows/"):
                seen.append(path)
                return {"workflow_runs": [older, self.run]}
            self.assertFalse(path.startswith("compare/"))
            return self.get(path, raw, limit)
        self.assertEqual(EV.reusable_run(self.current, mock.Mock(get=get), self.NOW), self.run)
        self.assertIn("branch=master", seen[0])
        self.assertIn("created=%3E%3D2026-09-23T03:00:00Z", seen[0])
        self.assertNotIn("head_sha=", seen[0])

    def test_post_validation_paths_are_read_only_after_validation(self):
        root = Path(__file__).resolve().parents[1]
        jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        reused = {"toolchain-image", "plan", "validate", "ops-service-selection", "validation-evidence", "freshness"}
        self.assertTrue(reused <= set(jobs))
        def code(text):
            return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        # verification-evidence.py names the entries as data (the allowlist).
        scripts = {p: code(p.read_text(errors="replace")) for p in (root / "scripts").rglob("*")
                   if p.is_file() and p.suffix in {".py", ".sh", ""} and p.name != "verification-evidence.py"}

        def pattern(path):
            found = rf"{re.escape(path.name)}\b"
            if path.suffix == ".py":
                found += rf"|\bimport\s+{re.escape(path.stem)}\b|\bfrom\s+{re.escape(path.stem)}\s+import\b"
            return found
        for entry in EV.POST_VALIDATION_PATHS:
            target = root / entry
            self.assertTrue(target.is_file(), entry)
            # Every script that can reach the entry, transitively (11-28:
            # sign-release-blob.sh calls release_pr.py).
            reach, frontier = {target}, [target]
            while frontier and entry.startswith("scripts/"):
                current = frontier.pop()
                for script, text in scripts.items():
                    if script not in reach and re.search(pattern(current), text):
                        reach.add(script)
                        frontier.append(script)
            for job in reused:
                body = json.dumps(jobs[job])
                for path in reach:
                    self.assertNotRegex(body, pattern(path), f"reused job {job} reaches {entry} via {path.name}")
        for prefix in EV.POST_VALIDATION_PREFIXES:
            matched = [p for p in root.rglob("*") if p.is_file() and p.relative_to(root).as_posix().startswith(prefix)]
            self.assertTrue(matched, f"post-validation prefix matched nothing: {prefix}")
            for job in reused:
                self.assertNotIn(f".ci-policy/{prefix}", json.dumps(jobs[job]))
            if prefix.startswith("scripts/"):
                for target in matched:
                    if target.suffix not in {".py", ".sh", ""}:
                        continue
                    reach, frontier = {target}, [target]
                    while frontier:
                        current = frontier.pop()
                        for script, text in scripts.items():
                            if script not in reach and re.search(pattern(current), text):
                                reach.add(script)
                                frontier.append(script)
                    for job in reused:
                        body = json.dumps(jobs[job])
                        for path in reach:
                            self.assertNotRegex(body, pattern(path), f"reused job {job} reaches {prefix} via {path.name}")
        # yueto-ci's own tests are never run by a reused job.
        for job in reused:
            self.assertNotRegex(json.dumps(jobs[job]), r"\.ci-policy/tests|pytest[^\n]*\btests/test_release_pr")

    def test_post_validation_exact_paths_exist_and_are_deduplicated(self):
        root = Path(__file__).resolve().parents[1]
        for entry in sorted(EV.POST_VALIDATION_PATHS):
            target = root / entry
            self.assertTrue(target.is_file(), f"POST_VALIDATION_PATHS entry missing from repository: {entry}")
            self.assertFalse(
                any(entry.startswith(prefix) for prefix in EV.POST_VALIDATION_PREFIXES),
                f"POST_VALIDATION_PATHS entry is redundantly covered by POST_VALIDATION_PREFIXES: {entry}",
            )
        for index, left in enumerate(EV.POST_VALIDATION_PREFIXES):
            for right in EV.POST_VALIDATION_PREFIXES[index + 1 :]:
                self.assertFalse(
                    left.startswith(right) or right.startswith(left),
                    f"overlapping POST_VALIDATION_PREFIXES: {left} vs {right}",
                )

    def test_script_tests_and_non_build_helpers_stay_post_validation(self):
        root = Path(__file__).resolve().parents[1]
        script_tests = sorted(
            p.relative_to(root).as_posix()
            for p in (root / "scripts").rglob("*.py")
            if p.name.startswith("test_") or p.name.endswith("_test.py")
        )
        self.assertGreaterEqual(len(script_tests), 4)
        for rel in script_tests:
            self.assertTrue(
                EV.is_post_validation_path(rel),
                f"script unit test {rel} must be in POST_VALIDATION_PATHS",
            )
        self.assertFalse(EV.is_post_validation_path("scripts/input_fingerprint/fingerprint.py"))

        def code(text: str) -> str:
            return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))

        build_body = json.dumps(yaml.safe_load(WORKFLOW.read_text())["jobs"])
        toolchain_body = json.dumps(
            yaml.safe_load((root / ".github/workflows/ci-toolchain.yml").read_text())["jobs"]
        )
        scripts = {
            p: code(p.read_text(errors="replace"))
            for p in sorted((root / "scripts").rglob("*"))
            if p.is_file() and p.suffix in {".py", ".sh", ""} and p.name != "verification-evidence.py"
        }

        def pattern(path: Path) -> str:
            found = rf"{re.escape(path.name)}\b"
            if path.suffix == ".py":
                found += rf"|\bimport\s+{re.escape(path.stem)}\b|\bfrom\s+{re.escape(path.stem)}\s+import\b"
            return found

        def reaches_product_ci(target: Path) -> bool:
            reach, frontier = {target}, [target]
            while frontier:
                current = frontier.pop()
                for script, text in scripts.items():
                    if script not in reach and re.search(pattern(current), text):
                        reach.add(script)
                        frontier.append(script)
            return any(
                re.search(pattern(path), build_body) or re.search(pattern(path), toolchain_body)
                for path in reach
            )

        helper_candidates: set[str] = {"scripts/run-policy-docker.sh"}
        for wf in sorted((root / ".github/workflows").glob("*.yml")):
            if wf.name in {"build.yml", "ci-toolchain.yml"}:
                continue
            for rel in re.findall(r"(?<!deadman/canonical/)scripts/[A-Za-z0-9_./-]+\.(?:py|sh)", code(wf.read_text())):
                if rel == "scripts/ci-check.sh":
                    continue
                target = root / rel
                if target.is_file() and not reaches_product_ci(target):
                    helper_candidates.add(rel)

        self.assertGreaterEqual(len(helper_candidates), 12)
        for rel in sorted(helper_candidates):
            self.assertTrue(
                EV.is_post_validation_path(rel),
                f"standalone weekly/policy helper {rel} is not used by build.yml and must be in POST_VALIDATION_PATHS",
            )
        with mock.patch.object(
            EV,
            "POST_VALIDATION_PATHS",
            EV.POST_VALIDATION_PATHS - {"scripts/install-verified-deadcode.sh"},
        ):
            self.assertFalse(EV.is_post_validation_path("scripts/install-verified-deadcode.sh"))

    def test_host_image_binds_major_family_on_hosted_vm_jobs(self):
        # Minor VM patches (e.g. 20260901.100.1 vs 20260907.300.1 on ubuntu-24.04)
        # reuse cleanly; a different major family (ubuntu-22.04) or missing header rejects.
        seen = []
        older_patch = self.log.replace("20260907.300.1", "20260901.100.1")
        wrong_major = self.log.replace("Image: ubuntu-24.04", "Image: ubuntu-22.04")

        def get(path, raw=False, limit=None):
            if path.startswith("actions/jobs/") and path.endswith("/logs") and limit:
                job = next(j for j in self.jobs if path == f"actions/jobs/{j['id']}/logs")
                seen.append(job["name"])
                return older_patch
            return self.get(path, raw, limit)
        self.assertEqual(EV.reusable_run(self.current, mock.Mock(get=get), self.NOW), self.run)
        self.assertEqual(sorted(seen), ["plan", "validation-evidence"])
        for host_job in ("plan", "validation-evidence"):
            def drifted(path, raw=False, limit=None, host_job=host_job):
                if limit:
                    job = next(j for j in self.jobs if path == f"actions/jobs/{j['id']}/logs")
                    return wrong_major if job["name"] == host_job else self.log
                return self.get(path, raw, limit)
            with self.subTest(host_job=host_job):
                self.assertIsNone(EV.reusable_run(self.current, mock.Mock(get=drifted), self.NOW))
        with mock.patch.dict(self.current, {"runner_arch": "ARM64"}):
            self.assertIsNone(self.decide())

    def test_container_jobs_exempt_from_host_image_are_digest_pinned(self):
        workflow = (Path(__file__).resolve().parents[1] / EV.WORKFLOW_PATH).read_text()
        for job in ("validate", "ops-service-selection"):
            block = workflow.split(f"\n  {job}:\n", 1)[1].split("\n    runs-on", 1)[0]
            self.assertRegex(block, r"ghcr\.io/onesyue/yueops-ci-toolchain@sha256:[0-9a-f]{64}")
        self.assertIn("matrix.board_role != 'e2e'", workflow)
        self.assertIn("validate-yueboard-e2e", EV.HOST_IMAGE_JOBS)

    def test_node_board_matrix_input_binds_evidence_without_splitting_premerge_and_ship(self):
        ref = "a" * 40
        row = {"validation": "yue-node", "node_profile": "vless", "ref": ref, "node_board_ref": "b" * 40}
        admission = {"identity": {"run_id": "1", "run_attempt": "1", "policy_revision": "c" * 40},
                     "admission_sha256": "test", "ops_plan": None, "board_revision": "d" * 40,
                     "validation_matrix": [row]}

        def digest(value):
            return EV.inputs_digest(value, [], "yue-node", "")

        self.assertEqual(digest(admission), digest(admission | {"validation_only": True}))
        self.assertNotEqual(digest(admission),
                            digest(admission | {"validation_matrix": [row | {"node_board_ref": "e" * 40}]}))

    def test_bound_inputs_survive_only_run_bookkeeping_changes(self):
        context = {"run_id": "1", "run_attempt": "1", "policy_revision": "c" * 40}
        admission = {"identity": dict(context), "admission_sha256": "old",
                     "ops_plan": {"context": dict(context), "plan_sha256": "old",
                                  "assignments": [{"id": "ordinary-000", "modules": ["a", "b"]},
                                                  {"id": "ordinary-001", "modules": ["c"]},
                                                  {"id": "serial", "modules": ["s"]}]},
                     "board_revision": "a" * 40, "validation_matrix": ["native"]}
        def digest(value, selection=None, migration="base"):
            return EV.inputs_digest(value, selection or [], "yueops", migration)
        expected = digest(admission)
        other = copy.deepcopy(admission)
        other["identity"]["run_id"] = other["ops_plan"]["context"]["run_id"] = "2"
        other["admission_sha256"] = other["ops_plan"]["plan_sha256"] = "new"
        self.assertEqual(expected, digest(other))
        # 11-28 46140696890 vs 46143358241: only the yueto-ci commit differed.
        # It is bound by same_validation_policy, not by the input digest.
        other["identity"]["policy_revision"] = other["ops_plan"]["context"]["policy_revision"] = "d" * 40
        self.assertEqual(expected, digest(other))
        for key, value in (("board_revision", "b" * 40), ("validation_matrix", ["serial"])):
            self.assertNotEqual(expected, digest(other | {key: value}))
        self.assertNotEqual(expected, digest(other, ["different-service"]))
        self.assertNotEqual(expected, digest(other, migration="different-base"))
        # A premerge (validation_only, owner-signature admission) and the ship of
        # the same SHA (signed-default-branch) bind the same test inputs; each
        # run re-checks its own admission.
        self.assertEqual(expected, digest(other | {"validation_only": True}))
        self.assertEqual(expected, digest(other | {"admission_rule": "signed-default-branch"}))
        # Timing re-balances ordinary groups; the module set and group count stay bound.
        rebalanced = copy.deepcopy(other)
        rebalanced["ops_plan"]["assignments"][:2] = [{"id": "ordinary-000", "modules": ["c", "a"]},
                                                     {"id": "ordinary-001", "modules": ["b"]}]
        self.assertEqual(expected, digest(rebalanced))
        for changed in ([{"id": "ordinary-000", "modules": ["a", "b"]}, {"id": "ordinary-001", "modules": []},
                         {"id": "serial", "modules": ["s"]}],
                        [{"id": "ordinary-000", "modules": ["a", "b", "c"]}, {"id": "serial", "modules": ["s"]}],
                        [{"id": "ordinary-000", "modules": ["a", "b"]}, {"id": "ordinary-001", "modules": ["s"]},
                         {"id": "serial", "modules": ["c"]}]):
            mutated = copy.deepcopy(other)
            mutated["ops_plan"]["assignments"] = changed
            self.assertNotEqual(expected, digest(mutated))
        for key in ("modules", "pytest_ini_sha256"):
            mutated = copy.deepcopy(other)
            mutated["ops_plan"][key] = "changed"
            self.assertNotEqual(expected, digest(mutated))

    def test_workflow_decision_and_publish_receipt(self):
        jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        steps = {step.get("id"): step for step in jobs["plan"]["steps"]}
        self.assertEqual(steps["evidence"]["env"]["REUSE_YUE_NODE"], "${{ vars.YUETO_REUSE_YUE_NODE || 'true' }}")
        self.assertEqual(steps["evidence"]["env"]["REUSE_YUEOPS"], "${{ vars.YUETO_REUSE_YUEOPS || 'true' }}")
        self.assertEqual(steps["evidence"]["env"]["REUSE_YUEBOARD"], "${{ vars.YUETO_REUSE_YUEBOARD || 'true' }}")
        self.assertEqual(steps["evidence"]["env"]["VALIDATION_ONLY"], "${{ inputs.validation_only && 'true' || 'false' }}")
        self.assertIn("steps.plan.outputs.resume != 'true'", steps["identity"]["if"])
        self.assertIn("evidence_run == ''", jobs["validate"]["if"])
        self.assertIn("evidence_run == ''", jobs["ops-service-selection"]["if"])
        self.assertNotIn("evidence_run", jobs["freshness"]["if"])
        checks = jobs["validation-evidence"]["steps"]
        receipt = next(s for s in checks if s.get("name", "").startswith("Record prior validation"))
        admit = next(s for s in checks if s.get("id") == "reused_services")
        self.assertIn("needs.freshness.result == 'success'", admit["if"])
        self.assertIn("success()", admit["if"])
        fetch = next(s for s in jobs["publish"]["steps"] if s.get("name") == "Download this service selection verdict")
        self.assertIn("needs.plan.outputs.evidence_run", fetch["with"]["run-id"])
        self.assertIn("needs.plan.outputs.evidence_attempt", fetch["with"]["name"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outfile = root / "output"
            row = {"service": "yue-bot", "validation": "yueops", "ref": self.REF}
            (root / "ops-admission.json").write_text(json.dumps({"validation_matrix": [row]}))
            env = dict(RUNNER_TEMP=tmp, GITHUB_OUTPUT=str(outfile), GITHUB_STEP_SUMMARY=str(root / "summary"),
                       GH_TOKEN="fake", VALIDATION_IDENTITY=BINDING, EVIDENCE_SELECTION=json.dumps([row]),
                       EVIDENCE_BUILDS=json.dumps([row]), EVIDENCE_SERVICE="yueops", EVIDENCE_REF=self.REF,
                       EVIDENCE_PROMOTE="true", GITHUB_REPOSITORY=self.current["repository"],
                       GITHUB_RUN_ID="99", GITHUB_RUN_ATTEMPT="1", GITHUB_REF="refs/heads/master",
                       GITHUB_SHA=self.current["head_sha"], DEFAULT_BRANCH="master",
                       ImageVersion=self.current["image_version"], REUSE_YUEOPS="true")
            self.run["created_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
            with mock.patch.dict(os.environ, env), mock.patch.object(sys, "argv", ["script", "decide"]), \
                    mock.patch.object(EV, "Api", return_value=self):
                EV.main()
                self.assertEqual(outfile.read_text().splitlines(), ["attempt=1", "run=7"])
                self.assertIn("REPRODUCED_BY_IDENTITY", (root / "summary").read_text())
                outfile.unlink()
                # validation_only=true reuses a prior green run on the same validation identity,
                # and a single Ops service (yue-bot) reuses a green service=yueops run!
                for override in (
                    {"REUSE_YUEOPS": ""},
                    {"REUSE_YUEOPS": "TRUE"},
                    {"EVIDENCE_PROMOTE": "false", "VALIDATION_ONLY": "true", "EVIDENCE_BUILDS": "[]"},
                    {"EVIDENCE_SERVICE": "yue-bot"},
                ):
                    with mock.patch.dict(os.environ, override):
                        EV.main()
                    self.assertEqual(outfile.read_text().splitlines(), ["attempt=1", "run=7"])
                    outfile.unlink()
                for override in ({"REUSE_YUEOPS": "false"}, {"REUSE_YUEOPS": " False "},
                                 {"REUSE_YUE_NODE": "true", "REUSE_YUEOPS": "false"},
                                 {"EVIDENCE_PROMOTE": "false"}, {"EVIDENCE_SELECTION": "[]"}):
                    with mock.patch.dict(os.environ, override), mock.patch.object(self, "get") as lookup:
                        EV.main()
                        lookup.assert_not_called()
                        self.assertFalse(outfile.exists())
                with mock.patch.object(self, "get", side_effect=PermissionError):
                    EV.main()
                self.assertFalse(outfile.exists())
            for status in ("failure", "cancelled", "skipped", "success"):
                ran = subprocess.run(["bash", "-c", receipt["run"]], capture_output=True,
                                     env=os.environ | env | dict(FRESHNESS=status, PRIOR_RUN="7", PRIOR_ATTEMPT="1"))
                self.assertEqual(ran.returncode == 0, status == "success")
                self.assertEqual((root / "ops-validation-evidence-99-1.json").exists(), status == "success")
            subprocess.run(["bash", "-c", admit["run"]], check=True, env=os.environ | env | {"BUILDS": json.dumps([row])})
            self.assertEqual(outfile.read_text().strip(), 'services={"yue-bot":true}')

    def test_yueboard_promotion_reuses_its_exact_premerge(self):
        # 2026-11-28: the yueboard ship of fbcf3f72 re-ran the 9-job
        # validation premerge 46154766867 had just passed. yueboard now uses the
        # same exact-SHA binding as yueops/yue-node, with the same kill switch.
        roles = ["components", "e2e", "frontends", "migration", "postgres", "quality", "race"]
        matrix = [{"service": "yueboard", "validation": "yueboard", "board_role": r, "ref": self.REF}
                  for r in roles]
        self.jobs = [dict(name=name, conclusion="success", status="completed", run_attempt=1,
                          labels=["ubuntu-24.04"], runner_group_name="GitHub Actions", id=i)
                     for i, name in enumerate(["plan", "validation-evidence",
                                               *EV.validation_job_names(matrix)])]
        self.log = PLAN_LOG.format(ref=self.REF).replace("SERVICE: yueops", "SERVICE: yueboard")
        self.run["created_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        self.run["display_title"] = f"Build & publish images yueboard {self.REF} [nonce:{'0' * 32}]"
        build = {"service": "yueboard", "validation": "yueboard", "ref": self.REF}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outfile = root / "output"
            (root / "ops-admission.json").write_text(json.dumps({"validation_matrix": matrix}))
            env = dict(RUNNER_TEMP=tmp, GITHUB_OUTPUT=str(outfile), GITHUB_STEP_SUMMARY=str(root / "summary"),
                       GH_TOKEN="fake", VALIDATION_IDENTITY=BINDING, EVIDENCE_SELECTION="[]",
                       EVIDENCE_BUILDS=json.dumps([build]), EVIDENCE_SERVICE="yueboard", EVIDENCE_REF=self.REF,
                       EVIDENCE_PROMOTE="true", GITHUB_REPOSITORY=self.current["repository"],
                       GITHUB_RUN_ID="99", GITHUB_RUN_ATTEMPT="1", GITHUB_REF="refs/heads/master",
                       GITHUB_SHA=self.current["head_sha"], DEFAULT_BRANCH="master",
                       ImageVersion=self.current["image_version"], REUSE_YUEBOARD="")
            with mock.patch.dict(os.environ, env), mock.patch.object(sys, "argv", ["script", "decide"]), \
                    mock.patch.object(EV, "Api", return_value=self):
                EV.main()
                self.assertEqual(outfile.read_text().splitlines(), ["attempt=1", "run=7"])
                outfile.unlink()
                for override in ({"REUSE_YUEBOARD": "false"}, {"REUSE_YUEOPS": "false", "REUSE_YUEBOARD": " False "},
                                 {"EVIDENCE_PROMOTE": "false"}):
                    with mock.patch.dict(os.environ, override), mock.patch.object(self, "get") as lookup:
                        EV.main()
                        lookup.assert_not_called()
                        self.assertFalse(outfile.exists())
                # A yueops kill switch does not disable yueboard reuse.
                with mock.patch.dict(os.environ, {"REUSE_YUEOPS": "false"}):
                    EV.main()
                self.assertEqual(outfile.read_text().splitlines(), ["attempt=1", "run=7"])

    def test_log_parsers(self) -> None:
        log = PLAN_LOG.format(ref=self.REF)
        self.assertEqual(EV.env_value(log, "VALIDATION_IDENTITY"), BINDING)
        self.assertIsNone(EV.env_value(log, "ABSENT"))
        self.assertEqual(EV.image_version(log), "20260907.300.1")
        provisioner = log.replace("##[group]Runner Image\n", "##[group]Runner Image Provisioner\n")
        self.assertEqual(EV.image_version(provisioner), "")
        self.assertEqual(
            EV.validation_job_names([{"validation": "yue-node", "node_profile": "hy2"},
                                     {"validation": "yue-node", "node_profile": "vless"},
                                     {"validation": "yueops"}]),
            ["validate-yue-node-hy2", "validate-yue-node-vless", "validate-yueops"],
        )
        self.assertEqual(
            EV.validation_job_names([{"validation": "yueops", "ops_role": role}
                                     for role in ("legacy", "reference", "ordinary-000",
                                                  "serial", "native")]),
            ["validate-yueops", "validate-yueops-native", "validate-yueops-ordinary-000",
             "validate-yueops-reference", "validate-yueops-serial"],
        )


if __name__ == "__main__":
    unittest.main()
