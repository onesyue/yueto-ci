"""Real Git and pytest controls for the disconnected Ops shard primitives."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from pytest_shards.collection import inspect_session, join_reference_collections, require_reference_join
from pytest_shards.reporting import aggregate
from pytest_shards.sharding import plan, validate_plan
from pytest_shards.support import encoded, sha
from pytest_shards.timing import detach_ordinary_weights


def _remove_signer_home(home):
    try:
        if gpgconf := shutil.which("gpgconf"):
            subprocess.run([gpgconf, "--homedir", str(home), "--kill", "gpg-agent"],
                           check=True, capture_output=True)
        else:
            # A partial setup might not have started an agent. Do not start one to kill it.
            subprocess.run(["gpg-connect-agent", "--homedir", str(home), "--no-autostart",
                            "KILLAGENT", "/bye"], capture_output=True)
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _signer_agent_running(home):
    if sys.platform == "linux":
        option = os.fsencode(home)
        for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
            try:
                args = cmdline.read_bytes().split(b"\0")
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            if any(flag == b"--homedir" and value == option for flag, value in zip(args, args[1:])):
                return True
        return False
    commands = subprocess.check_output(["ps", "-axww", "-o", "command="], text=True)
    for command in commands.splitlines():
        args = command.partition(" --homedir ")[2]
        if args == str(home) or args.startswith(f"{home} "):
            return True
    return False


class ShardPrimitives(unittest.TestCase):
    _signer_cache = None

    def _signer(self):
        cached = self._signer_cache
        if cached is not None:
            return cached
        gpg = shutil.which("gpg")
        if gpg is None:
            raise AssertionError("gpg is required to prove signature admission")
        home = Path(tempfile.mkdtemp(prefix="shard-signer-"))
        self.addCleanup(self._cleanup_signer, home)
        home.chmod(0o700)
        env = dict(os.environ, GNUPGHOME=str(home))
        subprocess.run(
            [gpg, "--batch", "--pinentry-mode", "loopback", "--passphrase", "",
             "--quick-generate-key", "Fixture <fixture@example.invalid>",
             "ed25519", "sign", "0"],
            env=env, check=True, capture_output=True)
        listing = subprocess.check_output([gpg, "--with-colons", "--list-keys"], env=env)
        fingerprint = next(
            line.split(b":")[9].decode() for line in listing.splitlines()
            if line.startswith(b"fpr:"))
        key = subprocess.check_output([gpg, "--export", fingerprint], env=env)
        cached = {"gpg": gpg, "home": str(home), "fingerprint": fingerprint, "key": key}
        self._signer_cache = cached
        return cached

    def _cleanup_signer(self, home):
        try:
            _remove_signer_home(home)
        finally:
            self._signer_cache = None

    def setUp(self):
        # Sibling tests call setUp directly and register doCleanups only after it succeeds.
        try:
            self._set_up()
        except BaseException:
            self.doCleanups()
            raise

    def _set_up(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="pytest shards ")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.source = self.base / "source"
        self.policy = self.base / "policy"
        self.site = self.base / "site"
        self.source.mkdir()
        (self.source / "scripts").mkdir()
        (self.source / "tests").mkdir()
        (self.source / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
        (self.source / "pytest.ini").write_text(
            "[pytest]\ntestpaths = tests\npython_files = test_*.py\n"
            "python_functions = test_*\nasyncio_mode = auto\n")
        (self.source / "scripts/run-pytest-parallel.sh").write_text(
            "#!/bin/sh\nexec python3 -m pytest -q\n")
        (self.source / "tests/test_a.py").write_text(
            "import pytest\n"
            "def test_pass(): pass\n"
            "@pytest.mark.skip(reason='existing fixture skip')\n"
            "def test_skip(): pass\n"
            "@pytest.mark.xfail(reason='existing fixture xfail')\n"
            "def test_xfail(): assert False\n")
        (self.source / "tests/test_b é.py").write_text(
            "import subprocess,sys\n"
            "def test_subtests(subtests):\n"
            "    for i in (1,2):\n"
            "        with subtests.test(i=i): assert i > 0\n"
            "def test_nested(tmp_path):\n"
            "    child=tmp_path/'test_nested_child.py'\n"
            "    child.write_text('def test_child(): pass\\n')\n"
            "    assert subprocess.run([sys.executable,'-m','pytest','-q',str(child)]).returncode==0\n")
        (self.source / "tests/test_c.py").write_text(
            "import os,pytest\n"
            "@pytest.fixture\n"
            "def context():\n"
            "    if os.environ.get('CASE_FAILURE')=='setup': pytest.fail('setup')\n"
            "    yield\n"
            "    if os.environ.get('CASE_FAILURE')=='teardown': pytest.fail('teardown')\n"
            "def test_case(context):\n"
            "    if os.environ.get('CASE_FAILURE')=='call': pytest.fail('call')\n"
            "    if os.environ.get('CASE_FAILURE')=='abort': os._exit(7)\n")
        (self.source / "tests/test_skip_module.py").write_text(
            "import pytest\npytest.skip('existing collection skip', allow_module_level=True)\n")
        (self.policy / "scripts").mkdir(parents=True)
        for name in ("lens_report.py", "lens-report-source.json", "pytest-timing.py",
                     "pytest-shards.py", "admission_diagnostics.py", "source_evidence.py",
                     "brand_literals.py"):
            shutil.copyfile(ROOT / "scripts" / name, self.policy / "scripts" / name)
        shutil.copytree(
            ROOT / "scripts" / "pytest_shards",
            self.policy / "scripts" / "pytest_shards",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        lib = self.policy / "scripts" / "lib"
        lib.mkdir(exist_ok=True)
        (lib / "ci_constants.py").write_bytes((ROOT / "scripts/lib/ci_constants.py").read_bytes())
        self.env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", TZ="UTC",
                        PYTEST_ADDOPTS="", PYTHONPATH=str(self.site),
                        GITHUB_REPOSITORY="onesyue/yueto-ci", GITHUB_RUN_ID="42",
                        GITHUB_RUN_ATTEMPT="1", RUNNER_OS="Linux", RUNNER_ARCH="X64",
                        ImageVersion="fixture-image")
        for key in ("LENS_REPORT", "LENS_REPORT_OWNER", "LENS_INVOCATION_ID", "PYTEST_PLUGINS"):
            self.env.pop(key, None)
        if getattr(self, "sign_commits", False):
            signer = self._signer()
            self.env["GNUPGHOME"] = signer["home"]
            policy_dir = self.policy / "policy"
            policy_dir.mkdir()
            (policy_dir / "yueops-owner.gpg").write_bytes(signer["key"])
            (policy_dir / "yueops-owner-signers.json").write_text(json.dumps({
                "schema": 1, "signer": signer["fingerprint"],
                "primary": signer["fingerprint"],
                "keyring_sha256": hashlib.sha256(signer["key"]).hexdigest(),
            }))
        for repo in (self.source, self.policy):
            if repo == self.source and getattr(self, "sign_commits", False):
                self.git(repo, "init", "-q", "-b", "master")
            else:
                self.git(repo, "init", "-q")
            self.git(repo, "add", ".")
            self.commit(repo)
        self.env["GITHUB_SHA"] = self.git(self.policy, "rev-parse", "HEAD").stdout.strip()
        self.context = {
            "policy_revision": self.env["GITHUB_SHA"], "board_revision": "b" * 40,
            "run_id": "42", "run_attempt": "1", "runner_os": "Linux",
            "runner_arch": "X64", "runner_image": "fixture-image",
        }
        self.plan = plan(self.source, self.context, 2, ["tests/test_c.py"])
        self.serial = next(a for a in self.plan["assignments"] if a["id"] == "serial")
        self.ordinal = 0

    def git(self, repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], env=self.env,
                              capture_output=True, text=True, check=True)

    def commit(self, repo):
        config = ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                  "-c", "commit.gpgsign=false"]
        sign = []
        if getattr(self, "sign_commits", False) and repo == self.source:
            signer = self._signer()
            config += ["-c", "user.signingkey=" + signer["fingerprint"],
                       "-c", "gpg.program=" + signer["gpg"]]
            sign = ["-S"]
        self.git(repo, *config, "commit", *sign, "-qm", "source fixture")

    def run_session(self, assignment=None, collect_only=False, **extra):
        """Materialize a real producer envelope around the actual pytest command."""
        self.ordinal += 1
        output = self.base / f"evidence-{self.ordinal}"
        env = self.env | extra
        env["GITHUB_JOB"] = "reference" if assignment is None else "ordinary-shards"
        command = [sys.executable, str(self.policy / "scripts/pytest-timing.py"),
                   "install", "--output", str(output), "--site", str(self.site)]
        installed = subprocess.run(command, cwd=self.source, env=env,
                                   capture_output=True, text=True, check=True, timeout=15)
        env["LENS_REPORT"] = str(output / "events.jsonl")
        env["LENS_INVOCATION_ID"] = installed.stdout.strip()
        modules = ["tests"] if assignment is None else assignment["modules"]
        argv = [sys.executable, "-m", "pytest",
                *( ["--collect-only"] if assignment is None or collect_only else []), "-q", *modules,
                "--junitxml", str(output / "pytest.xml")]
        selection = {
            "plan_sha256": self.plan["plan_sha256"],
            "assignment_id": "reference" if assignment is None else assignment["id"],
            "modules": modules, "pytest_argv": argv, "pytest_addopts": env["PYTEST_ADDOPTS"],
        }
        (output / "selection.json").write_text(json.dumps(selection))
        (output / "pytest-start-unix-ns.txt").write_text(str(time.time_ns()))
        result = subprocess.run(argv, cwd=self.source, env=env, capture_output=True,
                                text=True, timeout=25, check=False)
        (output / "pytest-finish-unix-ns.txt").write_text(str(time.time_ns()))
        (output / "pytest-exit-code.txt").write_text(str(result.returncode))
        (output / "pytest.log").write_text(result.stdout + result.stderr)
        return output, result

    def bundle(self):
        reference, result = self.run_session()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        directories = []
        for assignment in self.plan["assignments"]:
            output, result = self.run_session(assignment)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            directories.append(output)
        return reference, directories

    def reject(self, reference, directories, pattern=None):
        with self.assertRaises(ValueError) as error:
            aggregate(self.plan, reference, directories)
        if pattern:
            self.assertIn(pattern, str(error.exception))

    def mutate_json(self, directory, name, mutation):
        path = directory / name
        original = path.read_bytes()
        value = json.loads(original)
        mutation(value)
        path.write_text(json.dumps(value))
        self.addCleanup(path.write_bytes, original)
        return original

    def test_deterministic_plan_tracks_whole_modules_and_serial_ownership(self):
        self.assertEqual(self.plan, plan(self.source, self.context, 2, ["tests/test_c.py"]))
        modules = [p for a in self.plan["assignments"] for p in a["modules"]]
        self.assertEqual(sorted(modules), sorted(self.plan["modules"]))
        self.assertIn("tests/test_b é.py", modules)
        self.assertEqual(self.serial["modules"], ["tests/test_c.py"])
        self.assertEqual(validate_plan(self.plan), self.plan)

    def test_resealed_plan_rejects_ambiguous_inventory_and_malformed_assignments(self):
        def rename(value):
            old = value["assignments"][0]["modules"][0]
            new = "tests/test_nested\\case.py"
            value["modules"][new] = value["modules"].pop(old)
            value["assignments"][0]["modules"][0] = new

        for mutation in (
            rename,
            lambda p: p.update(schema=True),
            lambda p: p.update(source_revision=None),
            lambda p: p.update(recorder_sha256="short"),
            lambda p: p.update(assignments={}),
            lambda p: p["assignments"][0].update(id=None),
            lambda p: p["assignments"][0].update(modules=dict.fromkeys(p["assignments"][0]["modules"])),
            lambda p: p["assignments"][0]["modules"].pop(),
            lambda p: p["assignments"][0]["modules"].append(p["assignments"][1]["modules"][0]),
        ):
            value = copy.deepcopy(self.plan)
            mutation(value)
            value.pop("plan_sha256")
            value["plan_sha256"] = sha(encoded(value))
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                validate_plan(value)

    def test_measured_weights_rebalance_without_entering_the_plan_digest(self):
        heavy = {
            "tests/test_a.py": 100000,
            "tests/test_b é.py": 1000,
            "tests/test_skip_module.py": 1000,
        }
        weighted = plan(self.source, self.context, 2, ["tests/test_c.py"], weights=heavy)
        stored = detach_ordinary_weights(weighted)
        self.assertEqual(stored, heavy)
        self.assertNotIn("ordinary_weights", weighted)
        self.assertEqual(validate_plan(weighted), weighted)
        body = {key: value for key, value in weighted.items() if key != "plan_sha256"}
        self.assertEqual(weighted["plan_sha256"], sha(encoded(body)))
        groups = {item["id"]: item["modules"] for item in weighted["assignments"]}
        self.assertEqual(groups["ordinary-000"], ["tests/test_a.py"])
        self.assertEqual(groups["ordinary-001"], ["tests/test_b é.py", "tests/test_skip_module.py"])
        again = plan(self.source, self.context, 2, ["tests/test_c.py"], weights=stored)
        detach_ordinary_weights(again)
        self.assertEqual(again, weighted)
        ignored = plan(self.source, self.context, 2, ["tests/test_c.py"])
        self.assertEqual(ignored, self.plan)
        self.assertEqual(
            [item["modules"] for item in ignored["assignments"] if item["id"] == "ordinary-000"],
            [["tests/test_a.py", "tests/test_skip_module.py"]],
        )
        corrupt = self.base / "corrupt-events.jsonl"
        corrupt.write_text("{not json\n")
        self.assertEqual(
            plan(self.source, self.context, 2, ["tests/test_c.py"], timing=corrupt),
            self.plan)
        self.assertEqual(
            plan(self.source, self.context, 2, ["tests/test_c.py"],
                        timing=self.base / "missing-events.jsonl"),
            self.plan)

    def test_plan_rejects_wrong_root_dirty_untracked_and_configuration(self):
        with self.assertRaises(ValueError):
            plan(self.source / "tests", self.context, 2, [])
        path = self.source / "tests/test_a.py"
        original = path.read_bytes()
        path.write_text("dirty\n")
        with self.assertRaises(ValueError):
            plan(self.source, self.context, 2, [])
        path.write_bytes(original)
        untracked = self.source / "tests/test_extra.py"
        untracked.write_text("def test_extra(): pass\n")
        with self.assertRaises(ValueError):
            plan(self.source, self.context, 2, [])
        untracked.unlink()
        # An ignored conftest still executes during collection.
        self.git(self.source, "config", "core.excludesFile", str(self.base / "excludes"))
        (self.base / "excludes").write_text("conftest.py\n")
        ignored = self.source / "tests/conftest.py"
        ignored.write_text("raise RuntimeError('untracked collection hook')\n")
        with self.assertRaisesRegex(ValueError, "test Python input"):
            plan(self.source, self.context, 2, [])
        ignored.unlink()
        config = self.source / "pytest.ini"
        base_config = config.read_text()
        # Reviewed temp retention keys do not change collection.
        config.write_text(base_config + "tmp_path_retention_policy = failed\n"
                          "tmp_path_retention_count = 1\n")
        self.git(self.source, "add", "pytest.ini")
        self.commit(self.source)
        plan(self.source, self.context, 2, [])
        for extra in ("tmp_path_retention_policy = all\n",
                      "tmp_path_retention_count = 3\n"):
            config.write_text(base_config + extra)
            self.git(self.source, "add", "pytest.ini")
            self.commit(self.source)
            with self.assertRaisesRegex(ValueError, "unsupported"):
                plan(self.source, self.context, 2, [])
        config.write_text(base_config + "addopts = --ignore=tests/test_a.py\n")
        self.git(self.source, "add", "pytest.ini")
        self.commit(self.source)
        with self.assertRaisesRegex(ValueError, "unsupported"):
            plan(self.source, self.context, 2, [])

    def test_invalid_capacity_serial_assignment_empty_and_symlink_are_rejected(self):
        for count in (0, -1, True, 99):
            with self.subTest(count=count), self.assertRaises(ValueError):
                plan(self.source, self.context, count, [])
        for serial in (["../escape.py"], ["tests/test_c.py"] * 2):
            with self.subTest(serial=serial), self.assertRaises(ValueError):
                plan(self.source, self.context, 1, serial)
        path = self.source / "tests/test_a.py"
        path.unlink()
        path.symlink_to(self.source / "tests/test_c.py")
        self.git(self.source, "add", "tests/test_a.py")
        self.commit(self.source)
        with self.assertRaisesRegex(ValueError, "symlink"):
            plan(self.source, self.context, 2, [])
        self.git(self.source, "rm", "-r", "tests")
        self.commit(self.source)
        with self.assertRaisesRegex(ValueError, "empty"):
            plan(self.source, self.context, 1, [])

    def test_actual_root_conftest_and_collection_symlinks_require_owned_sources(self):
        hook = self.source / "conftest.py"
        external = self.base / "external-hook.py"
        content = "raise RuntimeError('controlled external collection hook')\n"
        hook.write_text(content)
        for ignored in (False, True):
            if ignored:
                excludes = self.base / "excludes"
                excludes.write_text("conftest.py\n")
                self.git(self.source, "config", "core.excludesFile", str(excludes))
            with self.subTest(ignored=ignored):
                _, result = self.run_session()
                self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
                self.assertIn("controlled external collection hook", result.stderr)
                with self.assertRaisesRegex(ValueError, "untracked root conftest"):
                    plan(self.source, self.context, 2, [])
        # A tracked in-repository collection hook remains a supported input.
        hook.write_text("def pytest_collection_modifyitems(items): assert items\n")
        self.git(self.source, "add", "-f", "conftest.py")
        self.commit(self.source)
        plan(self.source, self.context, 2, [])
        _, result = self.run_session()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        hook.unlink()
        external.write_text(content)
        for relative in ("conftest.py", "tests/conftest.py"):
            with self.subTest(relative=relative):
                path = self.source / relative
                path.symlink_to(external)
                self.git(self.source, "add", "-f", relative)
                self.commit(self.source)
                _, result = self.run_session()
                self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
                self.assertIn("controlled external collection hook", result.stderr)
                with self.assertRaisesRegex(ValueError, "symlink"):
                    plan(self.source, self.context, 2, [])
                self.git(self.source, "rm", relative)
                self.commit(self.source)

    def test_actual_pytest_ini_cuts_off_conftest_above_source_root(self):
        (self.base / "conftest.py").write_text(
            "raise RuntimeError('outside supported collection root')\n")
        self.assertEqual(self.plan, plan(self.source, self.context, 2,
                                              ["tests/test_c.py"]))
        _, result = self.run_session()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("6 tests collected", result.stdout)

    def test_actual_reference_and_shards_keep_skip_nested_subtest_and_readonly_evidence(self):
        reference, directories = self.bundle()
        before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                  for d in [reference, *directories] for p in d.iterdir()}
        result = aggregate(self.plan, reference, directories)
        self.assertEqual(result["status"], "ORDINARY_CORPUS_COMPLETE")
        self.assertEqual(result["case_count"], 6)
        self.assertFalse(result["release_acceptance"])
        self.assertEqual(result["native_and_skip_policy_acceptance"], "NOT_EVALUATED")
        self.assertEqual(result["modules_without_selected_cases"], ["tests/test_skip_module.py"])
        outcomes = [o["outcome"] for r in result["shards"] for o in r["nonpassing_outcomes"]]
        self.assertEqual(sorted(outcomes), ["skipped", "xfail"])
        self.assertFalse(any("test_child" in n for r in result["shards"] for n in r["nodeids"]))
        after = {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                 for d in [reference, *directories] for p in d.iterdir()}
        self.assertEqual(before, after)

    def test_verify_plan_is_deterministic_and_rejects_incomplete_coverage(self):
        reference, directories = self.bundle()
        path = self.base / "plan.json"
        path.write_text(json.dumps(self.plan))

        def verify(shards):
            return subprocess.run(
                [sys.executable, str(ROOT / "scripts/pytest-shards.py"), "verify-plan",
                 "--plan", str(path), "--reference", str(reference),
                 *(arg for shard in shards for arg in ("--shard", str(shard)))],
                capture_output=True, text=True, timeout=10, check=False)

        result = verify(directories)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, verify(reversed(directories)).stdout)
        self.assertEqual(json.loads(result.stdout), {
            "schema": 1, "plan_sha256": self.plan["plan_sha256"], "release_acceptance": False,
            "shard_counts": {"ordinary-000": 3, "ordinary-001": 2, "serial": 1},
            "collected_count": 6, "union_count": 6, "coverage_complete": True,
            "imbalance_ratio": 1.5,
        })
        for shards in (directories[:-1], [directories[0], directories[0], directories[-1]]):
            failure = verify(shards)
            self.assertEqual(failure.returncode, 1)
            self.assertEqual(failure.stdout, "")
            self.assertEqual(json.loads(failure.stderr)["status"], "REJECTED")
        events = reference / "events.jsonl"
        rows = [json.loads(line) for line in events.read_text().splitlines()]
        corpus = next(row for row in rows if row.get("event") == "collection_corpus")
        corpus["nodeids"].append("tests/test_a.py::test_missing")
        corpus["count"] += 1
        corpus["ordered_nodeids_sha256"] = sha(json.dumps(corpus["nodeids"], ensure_ascii=False).encode())
        events.write_text("".join(json.dumps(row) + "\n" for row in rows))
        failure = verify(directories)
        self.assertEqual(failure.returncode, 1)
        self.assertEqual(failure.stdout, "")
        self.assertNotIn("test_missing", failure.stderr)
        (directories[0] / "selection.json").write_text("[]")
        malformed = verify(directories)
        self.assertEqual(malformed.returncode, 1)
        self.assertEqual(json.loads(malformed.stderr)["status"], "REJECTED")

    def test_join_rechecks_reference_parts_and_collection_skips(self):
        reference = self.base / "split"
        parts = []
        ids = []
        directories = []
        for assignment in self.plan["assignments"]:
            output, result = self.run_session(assignment, collect_only=True)
            self.assertEqual(result.returncode, 0)
            part = reference / "parts" / assignment["id"]
            part.parent.mkdir(parents=True, exist_ok=True)
            output.rename(part)
            parts.append(inspect_session(part, self.plan, assignment | {"collect_only": True}))
            ids.append(assignment["id"])
            directory, result = self.run_session(assignment)
            self.assertEqual(result.returncode, 0)
            directories.append(directory)
        joined = join_reference_collections(parts)
        payload = {
            **joined, "schema": 1, "assignment_id": "reference", "parts": ids,
            "invocation_id": parts[0]["invocation_id"], "runner_context": parts[0]["runner_context"],
            "execution_context": parts[0]["execution_context"],
            "junit_sha256": sha(json.dumps(joined, sort_keys=True).encode()),
        }
        index = reference / "joined.json"
        index.write_text(json.dumps(payload))
        self.assertEqual(aggregate(self.plan, reference, directories)["case_count"], 6)
        rejected = reference / "rejected.json"
        rejected.write_text("{}")
        self.reject(reference, directories, "rejected execution")
        rejected.unlink()
        for change, message in (
            ({"parts": ids[:-1]}, "parts differ"),
            ({"nodeids": joined["nodeids"] * 2}, "duplicate reference"),
            ({"junit_sha256": "0" * 64}, "invalid reference join"),
        ):
            index.write_text(json.dumps(payload | change))
            self.reject(reference, directories, message)
        index.write_text(json.dumps(payload))
        exit_file = reference / "parts" / ids[-1] / "pytest-exit-code.txt"
        exit_file.write_text("1")
        self.reject(reference, directories, "exits disagree")
        exit_file.write_text("0")
        events = exit_file.with_name("events.jsonl")
        original = events.read_bytes()
        lines = original.splitlines(keepends=True)
        lines.insert(-1, b'{"outcome":"failed"}\n')
        events.write_bytes(b"".join(lines))
        self.reject(reference, directories, "failed outcome")
        events.write_bytes(original)
        metadata = exit_file.with_name("metadata.json")
        original = metadata.read_bytes()
        for bad in ([], json.loads(original) | {"identity": []}):
            metadata.write_text(json.dumps(bad))
            self.reject(reference, directories, "identity")
        metadata.write_bytes(original)
        xml = directories[0] / "pytest.xml"
        xml.write_bytes(xml.read_bytes().replace(b"existing collection skip", b"different skip"))
        self.reject(reference, directories, "different collection skips")

    def test_missing_duplicate_changed_plan_and_mismatched_identities_reject(self):
        reference, directories = self.bundle()
        self.reject(reference, directories[:-1], "missing")
        self.reject(reference, [directories[0]] * len(directories), "duplicate")
        for key, wrong in (("source_revision", "f" * 40), ("policy_revision", "f" * 40),
                           ("entry_sha256", "0" * 64), ("source_tracked_dirty", True)):
            with self.subTest(key=key):
                old = self.mutate_json(directories[0], "metadata.json",
                                       lambda d, k=key, v=wrong: d.update({k: v}))
                self.reject(reference, directories, "identity")
                (directories[0] / "metadata.json").write_bytes(old)
        for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "ImageVersion"):
            with self.subTest(key=key):
                old = self.mutate_json(directories[0], "metadata.json",
                                       lambda d, k=key: d["identity"].update({k: "other"}))
                self.reject(reference, directories,
                            "invocation digest" if key == "ImageVersion" else "identity")
                (directories[0] / "metadata.json").write_bytes(old)
        plan = copy.deepcopy(self.plan)
        plan["assignments"][0]["modules"] = plan["assignments"][1]["modules"]
        with self.assertRaisesRegex(ValueError, "digest"):
            aggregate(plan, reference, directories)

    def test_actual_sessions_bind_each_image_without_replacing_planning_provenance(self):
        reference, ran = self.run_session(ImageVersion="20261012.334.1")
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        directories = []
        for i, assignment in enumerate(self.plan["assignments"]):
            output, ran = self.run_session(assignment, ImageVersion=f"20261018.{340+i}.1")
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
            directories.append(output)
        result = aggregate(self.plan, reference, directories)
        observations = result["runner_observations"]
        self.assertEqual(observations["planning_runner_image"], "fixture-image")
        self.assertTrue(observations["mixed_execution_images"])
        self.assertEqual(observations["roles"]["reference"]["runner_image"], "20261012.334.1")
        self.assertEqual(len(observations["execution_images"]), len(directories) + 1)
        self.assertEqual(observations["performance_comparison"], "NOT_ESTABLISHED")
        self.assertEqual(result["case_count"], 6)
        self.assertFalse(result["release_acceptance"])

    def test_per_role_runtime_context_and_rejection_cannot_be_omitted_or_relabelled(self):
        reference, directories = self.bundle()
        path = directories[0] / "metadata.json"
        original = path.read_bytes()
        for key, value in (("RUNNER_OS", "Windows"), ("RUNNER_ARCH", "ARM64"),
                           ("ImageVersion", ""), ("ImageVersion", "UNKNOWN"),
                           ("ImageVersion", "line\nbreak")):
            with self.subTest(key=key, value=value):
                metadata = json.loads(original)
                metadata["identity"][key] = value
                path.write_text(json.dumps(metadata))
                self.reject(reference, directories, "runner")
        path.write_bytes(original)
        (directories[0] / "rejected.json").write_text('{"status":"REJECTED"}')
        self.reject(reference, directories, "rejected execution")

    def test_lost_case_deselection_and_missing_terminal_reject(self):
        reference, directories = self.bundle()
        first = directories[0]
        for mutation in ("terminal", "truncated", "exit", "selection", "session"):
            with self.subTest(mutation=mutation):
                clone = self.base / mutation
                shutil.copytree(first, clone)
                if mutation == "terminal":
                    rows = (clone / "events.jsonl").read_text().splitlines()
                    (clone / "events.jsonl").write_text("\n".join(rows[:-1]) + "\n")
                elif mutation == "truncated":
                    with (clone / "events.jsonl").open("a") as out:
                        out.write('{"event":')
                elif mutation == "exit":
                    (clone / "pytest-exit-code.txt").write_text("1")
                elif mutation == "session":
                    rows = [json.loads(r) for r in (clone / "events.jsonl").read_text().splitlines()]
                    for row in rows:
                        row.pop("session_id", None)
                    (clone / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
                else:
                    value = json.loads((clone / "selection.json").read_text())
                    value["modules"] = []
                    (clone / "selection.json").write_text(json.dumps(value))
                self.reject(reference, [clone, *directories[1:]])
        output, result = self.run_session(self.plan["assignments"][0], PYTEST_ADDOPTS="-k test_pass")
        self.assertEqual(result.returncode, 0)
        self.reject(reference, [output, *directories[1:]], "selection")
        # A false reference omitting a case cannot be constructed from the successful shards.
        rows = [json.loads(r) for r in (reference / "events.jsonl").read_text().splitlines()]
        corpus = next(r for r in rows if r.get("event") == "collection_corpus")
        corpus["nodeids"].pop()
        corpus["count"] -= 1
        corpus["ordered_nodeids_sha256"] = hashlib.sha256(
            json.dumps(corpus["nodeids"], ensure_ascii=False).encode()).hexdigest()
        (reference / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.reject(reference, directories, "union")

    def test_actual_setup_call_teardown_and_abrupt_exit_are_never_success(self):
        reference, _ = self.run_session()
        for kind in ("setup", "call", "teardown", "abort"):
            with self.subTest(kind=kind):
                output, result = self.run_session(self.serial, CASE_FAILURE=kind)
                self.assertNotEqual(result.returncode, 0)
                with self.assertRaises(ValueError):
                    inspect_session(output, self.plan, self.serial)
        self.assertTrue((reference / "events.jsonl").is_file())

    def test_actual_collection_error_is_not_missing_success(self):
        # Commit the failing module, so this is a legitimate but failing source identity.
        (self.source / "tests/test_c.py").write_text("raise RuntimeError('collection failure')\n")
        self.git(self.source, "add", "tests/test_c.py")
        self.commit(self.source)
        self.plan = plan(self.source, self.context, 2, ["tests/test_c.py"])
        output, result = self.run_session(self.plan["assignments"][-1])
        self.assertEqual(result.returncode, 2)
        with self.assertRaises(ValueError):
            inspect_session(output, self.plan, self.plan["assignments"][-1])

    def test_expected_empty_module_keeps_exit_five_and_never_counts_as_a_pass(self):
        self.plan = plan(self.source, self.context, 4, [])
        reference, result = self.run_session()
        self.assertEqual(result.returncode, 0)
        directories, empty = [], None
        for assignment in self.plan["assignments"]:
            output, result = self.run_session(assignment)
            directories.append(output)
            if assignment["modules"] == ["tests/test_skip_module.py"]:
                empty = output
                self.assertEqual(result.returncode, 5)
            else:
                self.assertEqual(result.returncode, 0)
        result = aggregate(self.plan, reference, directories)
        self.assertEqual(result["case_count"], 6)
        recorded = [r for r in result["shards"] if r["empty_assigned_collection"]]
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["pytest_process_exit_code"], 5)
        self.assertEqual(recorded[0]["nodeids"], [])
        self.assertEqual(result["plan_summary"]["shard_counts"][recorded[0]["assignment_id"]], 0)
        self.assertEqual(result["plan_summary"]["imbalance_ratio"], 2.0)
        self.assertIsNotNone(empty)

    def test_cli_errors_fail_closed_and_workflow_requires_join(self):
        context = self.base / "context.json"
        context.write_text(json.dumps(self.context))
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/pytest-shards.py"), "plan",
             "--source", str(self.source), "--context", str(context), "--shards", "0"],
            capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stderr)["status"], "REJECTED")
        workflow = (ROOT / ".github/workflows/build.yml").read_text()
        self.assertIn("pytest-shards.py join", workflow)
        build_job = workflow.split("\n  build:\n", 1)[1].split("\n  publish:\n", 1)[0]
        publish = workflow.split("\n  publish:\n", 1)[1]
        self.assertTrue(build_job.startswith("    needs: [plan]\n"))
        self.assertNotIn("Authorize and promote verified default-branch digest", build_job)
        self.assertNotIn("built-${SOURCE_SHA}", build_job)
        self.assertIn("needs: [build, plan, validate, validation-evidence, ops-service-selection]\n", publish)
        self.assertIn("Authorize and promote verified default-branch digest", publish)
        self.assertIn("built-${SOURCE_SHA}", publish)
        self.assertEqual(workflow.count("Authorize and promote verified default-branch digest"), 1)


    def test_two_module_reference_parts_union_and_reject_a_drop_or_skip_mismatch(self):
        ordinary = [item for item in self.plan["assignments"] if item["id"].startswith("ordinary-")]
        self.assertGreaterEqual(len(ordinary), 2)
        parts = []
        for assignment in ordinary:
            output, result = self.run_session(assignment, collect_only=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = [json.loads(line) for line in (output / "events.jsonl").read_text().splitlines()]
            corpus = next(row for row in rows if row.get("event") == "collection_corpus")
            parts.append({"nodeids": list(corpus["nodeids"]), "collection_skips": {}})
        joined = join_reference_collections(parts)
        self.assertEqual(set(joined["nodeids"]), set().union(*(part["nodeids"] for part in parts)))
        self.assertGreaterEqual(len({nodeid.split("::", 1)[0] for nodeid in joined["nodeids"]}), 2)
        dropped = [dict(parts[0], nodeids=parts[0]["nodeids"][:-1]), *parts[1:]]
        with self.assertRaisesRegex(ValueError, "missing node id"):
            require_reference_join(dropped, joined["nodeids"], {})
        mismatched = [parts[0], dict(parts[1], collection_skips={"tests/test_a.py": "other"})]
        with self.assertRaisesRegex(ValueError, "collection skip mismatch"):
            require_reference_join(mismatched, joined["nodeids"], {})

class ShardSignerCleanup(unittest.TestCase):
    def test_signer_cleanup_stops_agent_and_removes_home(self):
        fixture = ShardPrimitives()
        self.addCleanup(fixture.doCleanups)
        signer = fixture._signer()
        home = Path(signer["home"])
        self.addCleanup(lambda: _remove_signer_home(home) if home.exists() else None)
        self.assertIs(fixture._signer(), signer)
        self.assertTrue(home.is_dir())
        self.assertTrue(_signer_agent_running(home), f"no agent started for {home}")

        self.assertTrue(fixture.doCleanups())

        self.assert_signer_cleaned(fixture, home)

    def test_signer_cleanup_runs_when_manual_setup_fails(self):
        class SignedFixture(ShardPrimitives):
            sign_commits = True

        fixture = SignedFixture()
        self.addCleanup(fixture.doCleanups)
        homes = []
        check_output = subprocess.check_output

        def fail_key_listing(argv, **kwargs):
            if "--list-keys" not in argv:
                return check_output(argv, **kwargs)
            home = Path(kwargs["env"]["GNUPGHOME"])
            homes.append(home)
            self.addCleanup(lambda: _remove_signer_home(home) if home.exists() else None)
            self.assertTrue(_signer_agent_running(home), f"no agent started for {home}")
            raise subprocess.CalledProcessError(1, argv)

        with patch.object(subprocess, "check_output", side_effect=fail_key_listing):
            with self.assertRaises(subprocess.CalledProcessError):
                fixture.setUp()

        (home,) = homes
        self.assert_signer_cleaned(fixture, home)

    def assert_signer_cleaned(self, fixture, home):
        deadline = time.monotonic() + 3
        running = _signer_agent_running(home)
        while running and time.monotonic() < deadline:
            time.sleep(0.05)  # The kill request can return before the daemon exits.
            running = _signer_agent_running(home)
        self.assertEqual((running, home.exists()), (False, False),
                         f"(agent running, home exists) for {home}")
        self.assertIsNone(fixture._signer_cache)


if __name__ == "__main__":
    unittest.main()
