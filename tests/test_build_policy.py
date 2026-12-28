from __future__ import annotations

from workflow_source import workflow_text
import fnmatch
import glob
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
WORKFLOW = ROOT / ".github" / "workflows" / "build.yml"
POLICY_WORKFLOW = ROOT / ".github" / "workflows" / "policy-ci.yml"
IMAGE_RESCAN_WORKFLOW = ROOT / ".github" / "workflows" / "image-rescan.yml"
SERVICES = ROOT / "services.json"
VALIDATION_TARGETS = ROOT / "validation-targets.json"
README = ROOT / "README.md"
NATIVE_CONTRACT = ROOT / "native-node-contract.json"
NATIVE_VALIDATOR = ROOT / "scripts" / "validate-native-node-contract.py"
TARGET_PLANNER = ROOT / "scripts" / "plan-build-targets.sh"
YUEBOARD_AUTHORIZER = ROOT / "scripts" / "authorize-yueboard-promotion.sh"
YUEBOARD_PLAN_AUTHORIZER = ROOT / "scripts" / "authorize-yueboard-build-plan.sh"
BUILDX_INSTALLER = ROOT / "scripts" / "install-verified-buildx.sh"
BUILDX_SHA256 = "9447199cdb435f25880548343c128a4b6650e8891ee598905d8d29d39a8e359b"


def workflow_job_steps():
    for path in sorted(WORKFLOW_DIR.iterdir()):
        if path.suffix in {".yml", ".yaml"}:
            for job, definition in yaml.safe_load(path.read_text())["jobs"].items():
                yield path.name, job, definition.get("steps", [])


def buildkit_mirror_step() -> dict:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["toolchain-image"]["steps"]
    return next(step for step in steps if step.get("name") == "Mirror pinned BuildKit to GHCR")


class NativeNodeMakeChainTest(unittest.TestCase):
    """Drive the actual CLI; unrelated ABI inputs are a bounded static fixture."""

    PREFIX = (
        "VALID_BUILD_PROFILES := auto hy2 vless\n"
        ".PHONY: test test-vendored verify-fork-tags check-profile-deps\n"
        "verify-fork-tags:\n\tbash scripts/verify-fork-tags.sh\n"
        "check-profile-deps:\n\tsh scripts/check-profile-deps.sh\n"
    )
    BODY = (
        "\tbash scripts/test-check-vulnerabilities.sh\n"
        '\tgo test -race -count=1 -timeout $(TEST_TIMEOUT) -tags "$(TEST_COMMON_TAGS) yue_profile_hy2" ./...\n'
        '\tgo test -race -count=1 -timeout $(TEST_TIMEOUT) -tags "$(TEST_COMMON_TAGS) yue_profile_vless" ./...\n'
        "ifeq ($(shell uname -s),Linux)\n\tgo test ./native-fixture\n"
        "else\n\t$(MAKE) native-fixture\nendif\n"
    )
    CURRENT = "test: verify-fork-tags\n\t$(MAKE) test-vendored\ntest-vendored: check-profile-deps\n"
    LEGACY = "test: verify-fork-tags check-profile-deps\n"
    FORK_LEDGER = (
        "test: verify-fork-tags fork-ledger-check\n"
        "\t$(MAKE) test-vendored\n"
        "test-vendored: check-profile-deps\n"
    )
    FORK_LEDGER_PREFIX = (
        "VALID_BUILD_PROFILES := auto hy2 vless\n"
        ".PHONY: test test-vendored verify-fork-tags fork-ledger-check check-profile-deps\n"
        "verify-fork-tags:\n\tbash scripts/verify-fork-tags.sh\n"
        "fork-ledger-check:\n\tgo run ./tools/forkledger --check --release tools/forkledger/release-excerpt.yaml\n"
        "check-profile-deps:\n\tsh scripts/check-profile-deps.sh\n"
    )

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.node = self.root / "node"
        self.board = self.root / "board"
        contract = json.loads(NATIVE_CONTRACT.read_text())

        def write(path, value):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value, encoding="utf-8")

        files = {
            "Dockerfile": (
                "ARG BUILD_PROFILE=auto\n-o yue-node-hy2 ./cmd/yue-node\n"
                "-o yue-node-vless ./cmd/yue-node\n-o yue-node ./cmd/yue-node-launcher\n"
                "COPY --from=builder /build/yue-node* /usr/local/bin/"
            ),
            "cmd/yue-node-launcher/main.go": (
                "case capability.KernelHysteria:\ncase capability.KernelXray:\n"
                'target := filepath.Join(filepath.Dir(executable), "yue-node-"+profile)\n'
                "syscall.Exec(target"
            ),
            "scripts/check-profile-deps.sh": "yue_profile_hy2 yue_profile_vless profile dependency violation",
            "internal/capability/manifest.go": (
                'Role: ProfileHY2,\nInboundProtocols: []string{"hysteria", "hysteria2"},\n'
                'Role: ProfileVLESS,\nInboundProtocols:    []string{"vless"}\n'
                'StructuredOutbounds: []string{"vless", "socks", "http", "wireguard"}'
            ),
            # YTC v7 transport policy anchor.
            "internal/kernel/xray/runtime_config_nonvless.go": 'if network == "xhttp" || network == "splithttp" {}',
        }
        for path, value in files.items():
            write(self.node / path, value)
        packages = [
            ("config", 5, 0, "package config", ""),
            ("controlplane", 5, 0, '\n'.join(['"' + c + '"' for c in contract["presence"]["release_a_rollout_capabilities"]] + [
                '"crypto/rand"', "io.ReadFull(entropy, processRaw[:])", "ProcessInstanceId: c.processInstanceID",
                "PresenceInstanceId: p.cp.processInstanceID", "GetAcknowledgedUserGeneration()", "GetAcknowledgedDeviceGeneration()"]), ""),
            ("service", 8, 3, "s.kernel.UpdateGlobalDevices(users)\nDeviceState is an account-ID/IP projection\nruntime admission",
             "TestDeviceGenerationPublishesAccountIPAdmissionPolicy\naccount/IP generation was rejected"),
            ("model", 8, 0, "package model", ""),
            ("kernel/xray", 20, 10, "local∪global union\ncanonicalDeviceIP",
             "TestLimitDispatcherDeviceLimitUsesDeduplicatedLocalGlobalUnion"),
            ("kernel/hysteria", 8, 10, "local∪global union\ncanonicalDeviceIP",
             "TestDeviceLimitDeduplicatesCanonicalLocalGlobalUnion"),
        ]
        for package, count, tests, source, test in packages:
            for index in range(count):
                write(self.node / "internal" / package / f"fixture{index}.go", source)
            for index in range(tests):
                write(self.node / "internal" / package / f"fixture{index}_test.go", test)
        rpcs = contract["control"]["static_node_rpcs"] + [
            contract["control"]["machine_status_rpc"], contract["presence"]["report_rpc"]]
        proto = "reserved 15 to 20;\n" + "\n".join("rpc " + p.rsplit("/", 1)[-1] + "(" for p in rpcs)
        relative = "proto/yuenode/v1/yuenode.proto"
        write(self.node / relative, proto)
        write(self.board / relative, proto)
        write(self.node / "proto/CANONICAL.sha256", hashlib.sha256(proto.encode()).hexdigest() + "  yuenode/v1/yuenode.proto\n")

    def cli(self, makefile):
        (self.node / "Makefile").write_text(makefile)
        return subprocess.run(
            [sys.executable, "-B", str(NATIVE_VALIDATOR), "--kind", "yue-node",
             "--source", str(self.node), "--yueboard-contract-source", str(self.board)],
            capture_output=True, text=True, timeout=20, check=False,
        )

    def test_actual_cli_accepts_current_and_complete_legacy_test_chains(self):
        for topology in (self.CURRENT, self.LEGACY):
            with self.subTest(topology=topology):
                result = self.cli(self.PREFIX + topology + self.BODY)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("verified for yue-node", result.stdout)

    def test_actual_cli_accepts_fork_ledger_check_on_the_current_chain(self):
        result = self.cli(self.FORK_LEDGER_PREFIX + self.FORK_LEDGER + self.BODY)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("verified for yue-node", result.stdout)
        bad_recipe = self.FORK_LEDGER_PREFIX.replace(
            "go run ./tools/forkledger --check --release tools/forkledger/release-excerpt.yaml",
            "true",
        )
        self.assertNotEqual(self.cli(bad_recipe + self.FORK_LEDGER + self.BODY).returncode, 0)
        missing_phony = self.FORK_LEDGER_PREFIX.replace(
            ".PHONY: test test-vendored verify-fork-tags fork-ledger-check check-profile-deps\n",
            ".PHONY: test test-vendored verify-fork-tags check-profile-deps\n",
        )
        self.assertNotEqual(self.cli(missing_phony + self.FORK_LEDGER + self.BODY).returncode, 0)

    def test_owned_prerequisites_run_exactly_the_reviewed_commands(self):
        rules = (
            ".PHONY: check-runtime-constants test-owned-contracts\n"
            "check-runtime-constants:\n"
            '\tpython3 scripts/sync-host-paths.py --source "$(HOST_PATH_SOURCE)" --check\n'
            "\tpython3 scripts/check-runtime-constants.py\n"
            "test-owned-contracts:\n\tpython3 scripts/test_owned_contracts.py\n"
        )
        chain = self.CURRENT.rstrip() + " check-runtime-constants test-owned-contracts\n"
        good = self.PREFIX + rules + chain + self.BODY
        result = self.cli(good)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(self.cli(self.PREFIX + rules + self.LEGACY + self.BODY).returncode, 0)
        for old, new in (
            ("check-profile-deps check-runtime-constants test-owned-contracts\n", "check-profile-deps\n"),
            ("scripts/test_owned_contracts.py", "scripts/other.py"),
            (" --check\n", "\n"),
            ("scripts/check-runtime-constants.py", "scripts/other.py"),
        ):
            with self.subTest(old=old):
                self.assertNotEqual(self.cli(good.replace(old, new)).returncode, 0)

    def test_actual_cli_rejects_disconnected_or_ambiguous_current_targets(self):
        good = self.PREFIX + self.CURRENT + self.BODY
        mutations = {
            "no-verification": good.replace("test: verify-fork-tags\n", "test:\n"),
            "no-recursion": good.replace("\t$(MAKE) test-vendored\n", "\ttrue\n"),
            "ignored-recursion": good.replace("\t$(MAKE) test-vendored\n", "\t-$(MAKE) test-vendored\n"),
            "unused-delegation": good.replace("\t$(MAKE) test-vendored\n", "\ttrue\nunused:\n\t$(MAKE) test-vendored\n"),
            "no-profile": good.replace("test-vendored: check-profile-deps", "test-vendored:"),
            "commented-profile": good.replace("test-vendored: check-profile-deps", "test-vendored: # check-profile-deps"),
            "commented-chain": self.PREFIX + "test:\n\ttrue\n# " + self.CURRENT.replace("\n", "\n# ") + self.BODY,
            "conditional-chain": self.PREFIX + "ifeq (never,true)\n" + self.CURRENT + self.BODY + "endif\n",
            "duplicate-target": good + "test:\n\ttrue\n",
            "multi-target": good.replace("test: verify-fork-tags", "test unused: verify-fork-tags"),
            "missing-phony": good.replace(".PHONY: test ", ".PHONY: "),
            "verifier-noop": good.replace("\tbash scripts/verify-fork-tags.sh", "\ttrue # bash scripts/verify-fork-tags.sh"),
            "profile-noop": good.replace("\tsh scripts/check-profile-deps.sh", "\ttrue # sh scripts/check-profile-deps.sh"),
            "disconnected-body": good.replace("test-vendored: check-profile-deps\n", "test-vendored: check-profile-deps\n\ttrue\nunused:\n"),
            "missing-full-profile": good.replace(self.BODY.splitlines(keepends=True)[2], ""),
            "included-override": good + "include other.mk\n",
            "exported-shell-noop": "export SHELL := /bin/true\n" + good,
            "ignored-failures": good + ".IGNORE: test-vendored\n",
        }
        for name, source in mutations.items():
            with self.subTest(mutation=name):
                result = self.cli(source)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("yue-node Make test chain", result.stderr)

    def test_actual_cli_rejects_make_execution_flag_assignments(self):
        good = self.PREFIX + self.CURRENT + self.BODY
        controls = {
            "MAKEFLAGS": ("--ignore-errors", "--just-print"),
            "GNUMAKEFLAGS": ("--ignore-errors", "--just-print"),
            "MFLAGS": ("--ignore-errors", "--just-print"),
            "MAKEFILES": ("other.mk",),
        }
        for variable, values in controls.items():
            for prefix in ("", "export "):
                for flag in values:
                    with self.subTest(variable=variable, prefix=prefix, flag=flag):
                        result = self.cli(f"{prefix}{variable} := {flag}\n" + good)
                        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                        self.assertIn("unsupported control syntax", result.stderr)

    def test_actual_cli_rejects_legacy_strings_without_its_owned_body(self):
        good = self.PREFIX + self.LEGACY + self.BODY
        mutations = {
            "no-profile": good.replace(self.LEGACY, "test: verify-fork-tags\n"),
            "no-verification": good.replace(self.LEGACY, "test: check-profile-deps\n"),
            "detached-body": self.PREFIX + self.LEGACY + "\ttrue\nunused:\n" + self.BODY,
            "comment-only": self.PREFIX + "# " + self.LEGACY + "test:\n\ttrue\n",
            "conditional-body": self.PREFIX + self.LEGACY + "ifeq (never,true)\n" + self.BODY + "endif\n",
        }
        for name, source in mutations.items():
            with self.subTest(mutation=name):
                result = self.cli(source)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("yue-node Make test chain", result.stderr)


class NativeFragmentWhitespaceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("fragment_contract", NATIVE_VALIDATOR)
        cls.guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.guard)

    def test_alignment_spacing_on_both_sides(self):
        for source_spacing in (" ", "    ", "\t\t"):
            for fragment_spacing in (" ", "    ", "\t"):
                source = '"applied_user_ids":' + source_spacing + '[]int64{uid}'
                fragment = '"applied_user_ids":' + fragment_spacing + '[]int64{uid}'
                with self.subTest(source=source, fragment=fragment):
                    self.guard.require(source, [fragment], "device API")
                    with self.assertRaisesRegex(RuntimeError, "retired contract fragments"):
                        self.guard.forbid(source, [fragment], "device API")
                    with self.assertRaisesRegex(RuntimeError, "retired contract fragments"):
                        self.guard.forbid_casefold(source.upper(), [fragment], "device API")

    def test_semantics_and_line_boundaries_remain_required(self):
        fragment = '"applied_user_ids":    []int64{uid}'
        for source in (
            '"applied_user_ids": []int64{otherUID}',
            '"applied_user_ids": []int32{uid}',
            '"applied_device_ids": []int64{uid}',
            '"applied_user_ids":\n[]int64{uid}',
            '"applied_user_ids":[]int64{uid}',
        ):
            with self.subTest(source=source):
                with self.assertRaisesRegex(RuntimeError, "missing native contract fragments"):
                    self.guard.require(source, [fragment], "device API")
                self.guard.forbid(source, [fragment], "device API")


class PublishedWidgetContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("widget_contract", NATIVE_VALIDATOR)
        cls.guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.guard)

    MODEL = """function scDeviceIdentityModel(dv){
      const rows=dv.identities.map(i=>({kind:'identity'}));
      const onlineIdentities=dv.identities.filter(i=>i.online).length;
      return {rows,onlineIdentities,sharedIps:[...new Set(dv.ips)],
        unmatchedOnline:Math.max(dv.count-onlineIdentities,0)};
    }var SC_RESET_OPERATION_PREFIX='fixture';"""

    def test_public_identity_behavior_and_bounded_failures(self):
        self.guard.validate_widget_identity_artifact(self.MODEL)
        mutations = {
            "network_rows": self.MODEL.replace("return {rows,", "dv.ips.forEach(()=>rows.push({kind:'identity'}));return {rows,"),
            "network_count": self.MODEL.replace("dv.count-onlineIdentities", "0"),
            "duplicates": self.MODEL.replace("[...new Set(dv.ips)]", "dv.ips"),
            "missing": self.MODEL.replace("scDeviceIdentityModel", "missingModel"),
            "duplicate": self.MODEL + self.MODEL,
            "unbounded": self.MODEL.replace("const rows=", "while(true){};const rows="),
            "host_access": self.MODEL.replace("const rows=", "process.exit(0);const rows="),
        }
        for name, artifact in mutations.items():
            with self.subTest(mutation=name), self.assertRaises(RuntimeError):
                self.guard.validate_widget_identity_artifact(artifact)

    def test_public_projection_rejects_consumer_manifest_and_source_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative in ("checkin-api/static", "nginx/html/assets", "site/scripts"):
                (root / relative).mkdir(parents=True)
            api = root / "checkin-api/static/chat-widget.js"
            site = root / "nginx/html/assets/chat-widget.js"
            manifest = root / "site/published.json"
            generator = root / "site/scripts/lib.mjs"
            source_digest = "a" * 64
            body = self.MODEL.encode()
            data = {"inputs_sha256": source_digest, "files": {"assets/chat-widget.js": hashlib.sha256(body).hexdigest()}}
            for mutation in (None, "api", "site", "manifest", "source", "model"):
                with self.subTest(mutation=mutation):
                    api.write_bytes(body)
                    site.write_bytes(body)
                    manifest.write_text(json.dumps(data))
                    generator.write_text("export function inputsDigest(){return '" + source_digest + "';}")
                    if mutation in ("api", "site"):
                        (api if mutation == "api" else site).write_bytes(body + b"changed")
                    elif mutation == "manifest":
                        manifest.write_text(json.dumps(dict(data, files={})))
                    elif mutation == "source":
                        generator.write_text("export function inputsDigest(){return 'changed';}")
                    elif mutation == "model":
                        invalid = body.replace(b"dv.count-onlineIdentities", b"0")
                        api.write_bytes(invalid)
                        site.write_bytes(invalid)
                        manifest.write_text(json.dumps(dict(data, files={"assets/chat-widget.js": hashlib.sha256(invalid).hexdigest()})))
                    if mutation is None:
                        self.assertEqual(self.guard.validate_widget_projection(root), self.MODEL)
                    else:
                        with self.assertRaises(RuntimeError):
                            self.guard.validate_widget_projection(root)


class LockedPythonDualAuditTest(unittest.TestCase):
    def test_both_provider_results_are_required_without_skips(self) -> None:
        source = workflow_text(WORKFLOW)
        loop = re.search(r"^          for vulnerability_service in pypi osv; do\n.*?^          done\n",
                         source, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(loop, "both fresh advisory providers must be audited")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "cache").mkdir()
            (root / "reports").mkdir()
            (root / "requirements.txt").write_text("fixture==1.0\n")
            uv = root / "uv"
            uv.write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
for required in ('--frozen', '--only-group', '--require-hashes', '--disable-pip', '--strict', '--cache-dir'):
    assert required in args, required
provider = args[args.index('--vulnerability-service') + 1]
assert provider in ('pypi', 'osv')
with open(os.environ['AUDIT_CALLS'], 'a') as f:
    f.write(provider + '\\n')
behavior = os.environ['AUDIT_BEHAVIOR'] if provider == os.environ['AUDIT_FAILURE_PROVIDER'] else 'clean'
if behavior == 'error':
    raise SystemExit(7)
rows = [{'name': 'fixture-' + str(i), 'version': '1.0', 'vulns': []} for i in range(139)]
if behavior == 'vulnerability':
    rows[0]['vulns'] = [{'id': 'GHSA-fixture'}]
if behavior == 'skip':
    rows[0]['skip_reason'] = 'fixture dependency could not be audited'
if behavior == 'incomplete':
    rows = rows[:1]
pathlib.Path(args[args.index('--output') + 1]).write_text(json.dumps({'dependencies': rows}))
''')
            uv.chmod(0o755)
            for provider, behavior in (("pypi", "clean"), ("pypi", "error"), ("osv", "error"),
                                       ("pypi", "vulnerability"), ("osv", "vulnerability"),
                                       ("pypi", "skip"), ("osv", "skip"), ("osv", "incomplete")):
                with self.subTest(provider=provider, behavior=behavior):
                    calls = root / "calls"
                    calls.write_text("")
                    env = dict(os.environ, PATH=str(root) + os.pathsep + os.environ["PATH"],
                               python_lock_audit=str(root / "requirements.txt"),
                               python_audit_cache=str(root / "cache"),
                               python_audit_reports=str(root / "reports"), AUDIT_CALLS=str(calls),
                               AUDIT_FAILURE_PROVIDER=provider, AUDIT_BEHAVIOR=behavior)
                    result = subprocess.run(["bash", "-euo", "pipefail", "-c", textwrap.dedent(loop.group())],
                                            env=env, capture_output=True, text=True, timeout=15)
                    if behavior == "clean":
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(calls.read_text().splitlines(), ["pypi", "osv"])
                    else:
                        self.assertNotEqual(result.returncode, 0, "an incomplete audit must never pass")


class LockedPythonAuditRetentionTest(unittest.TestCase):
    def step(self, name):
        match = re.search(
            rf"^      - name: {re.escape(name)}\n(?P<body>(?:(?!^      - |^  [a-z]).*\n)*)",
            workflow_text(WORKFLOW), re.MULTILINE)
        self.assertIsNotNone(match, name)
        body = match.group("body")
        script = re.search(r"^        run: \|\n((?:          .*\n|\n)*)", body, re.MULTILINE)
        return body, textwrap.dedent(script.group(1)) if script else ""

    def run_audit(self, behavior="clean", provider="pypi", role="native", missing_env=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        source, runner, bindir = root / "source", root / "runner", root / "bin"
        for path in (source, runner, bindir):
            path.mkdir()
        uv = bindir / "uv"
        uv.write_text(f"#!{sys.executable}\n" + textwrap.dedent('''
            import json, os, pathlib, sys
            args = sys.argv[1:]
            root = pathlib.Path(os.environ['AUDIT_FIXTURE_ROOT'])
            def record(value):
                with (root / 'calls').open('a') as handle: handle.write(value + '\\n')
            if args[0] == 'export':
                record('export')
                if os.environ['AUDIT_BEHAVIOR'] == 'pre-audit': raise SystemExit(12)
                pathlib.Path(args[args.index('--output-file') + 1]).write_text('fixture==1.0\\n')
                raise SystemExit(0)
            assert 'pip-audit' in args
            for required in ('--frozen', '--only-group', '--require-hashes', '--disable-pip', '--strict', '--cache-dir'):
                assert required in args, required
            provider = args[args.index('--vulnerability-service') + 1]
            assert provider in ('pypi', 'osv')
            record(provider)
            behavior = os.environ['AUDIT_BEHAVIOR'] if provider == os.environ['AUDIT_FAILURE_PROVIDER'] else 'clean'
            if behavior == 'error': raise SystemExit(7)
            rows = [{'name':'fixture-' + str(i), 'version':'1.0', 'vulns':[]} for i in range(139)]
            if behavior in ('vulnerability', 'zero-exit-vulnerability'):
                rows[0]['vulns'] = [{'id':'GHSA-fixture'}]
            if behavior == 'skip': rows[0]['skip_reason'] = 'fixture missing metadata'
            if behavior == 'incomplete': rows = rows[:1]
            raw = '{malformed' if behavior == 'malformed' else json.dumps({'dependencies':rows})
            pathlib.Path(args[args.index('--output') + 1]).write_text(raw)
            (root / (provider + '.expected')).write_text(raw)
            raise SystemExit(1 if behavior == 'vulnerability' else 0)
        '''))
        uv.chmod(0o755)
        env = dict(os.environ, PATH=str(bindir) + os.pathsep + os.environ["PATH"],
                   RUNNER_TEMP=str(runner), OPS_ROLE=role, GITHUB_RUN_ID="12345",
                   GITHUB_RUN_ATTEMPT="2", AUDIT_FIXTURE_ROOT=str(root),
                   AUDIT_BEHAVIOR=behavior, AUDIT_FAILURE_PROVIDER=provider,
                   PYTHONDONTWRITEBYTECODE="1")
        if missing_env:
            env.pop(missing_env)
        _, script = self.step("Audit YueOps locked Python dependencies")
        result = subprocess.run(["bash", "-c", script], cwd=source, env=env,
                                capture_output=True, text=True, timeout=20, check=False)
        calls = (root / "calls").read_text().splitlines() if (root / "calls").exists() else []
        return result, root, runner, calls

    def assert_retained(self, root, runner, providers):
        reports = list(runner.glob("python-audit-reports.*/*.json"))
        self.assertEqual(sorted(p.name for p in reports), sorted(p + ".json" for p in providers))
        for path in reports:
            self.assertEqual(path.read_bytes(), (root / (path.stem + ".expected")).read_bytes())
        for prefix in ("security-scan.", "python-lock-audit.", "python-audit-cache."):
            self.assertFalse(list(runner.glob(prefix + "*")), prefix)
        self.assertFalse((runner / "ops-shard-evidence").exists())
        self.assertFalse(list(runner.rglob("native.json")))
        self.assertFalse(list(runner.rglob("native-context.json")))

    def test_failed_provider_json_survives_actual_exit_cleanup(self):
        for role in ("native", "legacy"):
            for provider in ("pypi", "osv"):
                with self.subTest(role=role, provider=provider):
                    result, root, runner, calls = self.run_audit("vulnerability", provider, role)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    providers = ["pypi"] if provider == "pypi" else ["pypi", "osv"]
                    self.assertEqual(calls, ["export", *providers])
                    self.assert_retained(root, runner, providers)

    def test_clean_reports_survive_and_no_output_failure_is_not_fabricated(self):
        for role in ("native", "legacy"):
            with self.subTest(role=role):
                result, root, runner, calls = self.run_audit(role=role)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, ["export", "pypi", "osv"])
                self.assert_retained(root, runner, ["pypi", "osv"])
        for behavior, provider, expected, providers in (
                ("pre-audit", "pypi", 12, []), ("error", "pypi", 7, []),
                ("error", "osv", 7, ["pypi"])):
            with self.subTest(behavior=behavior, provider=provider):
                result, root, runner, calls = self.run_audit(behavior, provider)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(calls, ["export", *providers, *([provider] if behavior == "error" else [])])
                self.assert_retained(root, runner, providers)

    def test_real_jq_refusals_keep_original_reports_without_later_work(self):
        for behavior in ("malformed", "incomplete", "skip", "zero-exit-vulnerability"):
            with self.subTest(behavior=behavior):
                result, root, runner, calls = self.run_audit(behavior)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, ["export", "pypi"])
                self.assert_retained(root, runner, ["pypi"])

    def test_missing_run_attempt_or_role_refuses_unbound_diagnostics(self):
        for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "OPS_ROLE"):
            with self.subTest(key=key):
                result, _, runner, calls = self.run_audit(missing_env=key)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])
                self.assertFalse(list(runner.glob("python-audit-reports.*/*.json")))
                self.assertFalse((runner / "ops-shard-evidence").exists())

    def test_diagnostic_upload_is_bound_and_cannot_supply_native_evidence(self):
        body, _ = self.step("Retain Ops Python audit diagnostics")
        self.assertIn("if: always() && matrix.validation == 'yueops' && (matrix.ops_role == 'native' || matrix.ops_role == 'legacy')", body)
        self.assertIn("if-no-files-found: warn", body)
        self.assertIn("retention-days: 14", body)
        self.assertIn("uses: actions/upload-artifact@043fb46d1a93c77aae656e7c1c64a875d1fc6a0a", body)
        backend, _ = self.step("Audit YueOps locked Python dependencies")
        self.assertIn("OPS_ROLE: ${{ matrix.ops_role }}", backend)
        name = re.search(r"^          name: (.*)$", body, re.MULTILINE).group(1)
        path = re.search(r"^          path: (.*)$", body, re.MULTILINE).group(1)
        for role in ("native", "legacy"):
            result, root, runner, _ = self.run_audit(role=role)
            self.assertEqual(result.returncode, 0, result.stderr)
            replacements = {"runner.temp": str(runner), "github.run_id": "12345",
                            "github.run_attempt": "2", "matrix.ops_role": role}
            rendered_name, rendered_path = name, path
            for key, value in replacements.items():
                rendered_name = rendered_name.replace("${{ " + key + " }}", value)
                rendered_path = rendered_path.replace("${{ " + key + " }}", value)
            self.assertFalse(fnmatch.fnmatchcase(rendered_name, "ops-shard-12345-2-*"))
            self.assertEqual(rendered_name, "ops-audit-diagnostics-12345-2-" + role)
            self.assert_retained(root, runner, ["pypi", "osv"])
            other = runner / ("python-audit-reports.12344.2." + role + ".old")
            other.mkdir()
            (other / "pypi.json").write_text('{"previous_run":true}')
            current = next(runner.glob("python-audit-reports.12345.2." + role + ".*"))
            (current / "not-a-provider.txt").write_text("must not upload")
            selected = [Path(p) for p in glob.glob(rendered_path)]
            self.assertEqual(sorted(p.name for p in selected), ["osv.json", "pypi.json"])
            self.assertTrue(all(p.parent == current for p in selected))


class VerifiedBuildxTest(unittest.TestCase):
    """Exercise the shell installer and the preinstalled-runner reuse path."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.config = self.base / "docker"
        (self.config / "cli-plugins").mkdir(parents=True)
        self.plugin = self.config / "cli-plugins" / "docker-buildx"
        self.plugin.write_text("#!/bin/sh\necho 'github.com/docker/buildx v0.37.0 old'\n")
        self.plugin.chmod(0o755)
        self.artifact = self.base / "artifact"
        self.artifact.write_text(
            "#!/bin/sh\n"
            'echo executed >> "$TEST_EXECUTIONS"\n'
            "echo 'github.com/docker/buildx v0.37.1 0b265a9'\n"
        )
        self.digest = hashlib.sha256(self.artifact.read_bytes()).hexdigest()
        self.env = {
            **os.environ,
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "DOCKER_CONFIG": str(self.config),
            "RUNNER_TEMP": str(self.base),
            "TEST_ARTIFACT": str(self.artifact),
            "TEST_DOWNLOADS": str(self.base / "downloads"),
            "TEST_EXECUTIONS": str(self.base / "executions"),
        }
        # Production runners are Linux/GNU; use Homebrew's real GNU verifier
        # when running this same shell behavior suite on a macOS workstation.
        if os.uname().sysname == "Darwin" and shutil.which("gsha256sum"):
            (self.bin / "sha256sum").symlink_to(shutil.which("gsha256sum"))
        self.shim("uname", 'case "$1" in -s) echo Linux;; -m) echo x86_64;; esac\n')
        self.shim(
            "curl",
            'echo download >> "$TEST_DOWNLOADS"\n'
            '[ "${TEST_DOWNLOAD_FAIL:-0}" = 0 ] || exit 22\n'
            'while [ "$#" -gt 0 ]; do\n'
            '  if [ "$1" = --output ]; then cp "$TEST_ARTIFACT" "$2"; exit; fi\n'
            '  shift\n'
            'done\nexit 64\n',
        )
        self.shim(
            "docker",
            '[ "$1" = buildx ] && [ "$2" = version ] || exit 64\n'
            'if [ "${TEST_SHADOW_PLUGIN:-0}" = 1 ]; then\n'
            "  echo 'github.com/docker/buildx v0.37.0 shadow'\n"
            "else\n"
            '  exec "$DOCKER_CONFIG/cli-plugins/docker-buildx" version\n'
            "fi\n",
        )

    def shim(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text("#!/bin/sh\nset -eu\n" + body)
        path.chmod(0o755)

    def run_installer(self, *, corrupt: bool = False) -> subprocess.CompletedProcess:
        self.assertTrue(BUILDX_INSTALLER.is_file(), "missing verified installer")
        source = BUILDX_INSTALLER.read_text()
        self.assertEqual(source.count(BUILDX_SHA256), 1)
        # Only replace the fixed public digest with our executable test fixture;
        # production deliberately has no hash/version override environment hook.
        (self.base / "ci-retry.sh").write_text((ROOT / "scripts/ci-retry.sh").read_text())
        candidate = self.base / "installer.sh"
        candidate.write_text(source.replace(BUILDX_SHA256, self.digest))
        if corrupt:
            self.artifact.write_text("#!/bin/sh\nexit 99\n")
        return subprocess.run(
            ["bash", str(candidate)], env=self.env, text=True,
            capture_output=True, timeout=15,
        )

    def test_preinstalled_old_runner_is_replaced_before_action_reuse(self) -> None:
        workflow = workflow_text(WORKFLOW)
        setup = workflow.index("- name: Set up Docker Buildx")
        # Actual pinned setup action reuses an available plugin when version is
        # unspecified. Exercise the install step before that normal action path.
        if "- name: Install verified Docker Buildx" in workflow[:setup]:
            result = self.run_installer()
            self.assertEqual(result.returncode, 0, result.stderr)
        actual = subprocess.check_output(
            ["docker", "buildx", "version"], env=self.env, text=True
        ).strip()
        self.assertRegex(actual, r"^github\.com/docker/buildx v0\.37\.1 ")

    def test_all_real_workflow_consumers_have_prior_verified_install(self) -> None:
        consumers = []
        for path in sorted(WORKFLOW_DIR.glob("*.yml")):
            text = path.read_text().split("\njobs:\n", 1)[1]
            for block in re.split(r"(?m)(?=^  [A-Za-z0-9_-]+:\s*$)", text):
                use = re.search(
                    r"docker\s+buildx\b|uses:\s*docker/setup-buildx-action@", block
                )
                if use is None:
                    continue
                consumers.append((path.name, block.splitlines()[0].strip()))
                with self.subTest(consumer=consumers[-1]):
                    before = block[:use.start()]
                    self.assertIn("- name: Install verified Docker Buildx", before)
                    self.assertRegex(
                        before, r"run: bash (?:\.ci-policy/)?scripts/install-verified-buildx\.sh"
                    )
        self.assertEqual(set(consumers), {
            ("build.yml", "build:"),
            ("build.yml", "publish:"),
            ("build.yml", "toolchain-image:"),
            ("image-rescan.yml", "scan:"),
        })

    def test_fixed_official_artifact_and_https_only_download(self) -> None:
        self.assertTrue(BUILDX_INSTALLER.is_file())
        source = BUILDX_INSTALLER.read_text()
        self.assertIn("readonly BUILDX_VERSION='v0.37.1'", source)
        self.assertIn(BUILDX_SHA256, source)
        self.assertIn("--proto '=https' --proto-redir '=https'", source)
        self.assertIn("sha256sum --check --strict", source)
        self.assertNotIn("${BUILDX_SHA256", source)
        self.assertNotIn("${BUILDX_VERSION:-", source)

    def test_good_artifact_replaces_old_plugin_without_daemon_commands(self) -> None:
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.plugin.read_bytes(), self.artifact.read_bytes())
        self.assertEqual(self.plugin.stat().st_mode & 0o777, 0o755)
        self.assertTrue((self.base / "executions").is_file())
        self.assertEqual(list(self.base.glob("yueto-buildx.*")), [])

    def test_wrong_digest_never_executes_or_overwrites_old_plugin(self) -> None:
        old = self.plugin.read_bytes()
        result = self.run_installer(corrupt=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.plugin.read_bytes(), old)
        self.assertFalse((self.base / "executions").exists())

    def test_download_failure_never_accepts_existing_old_version(self) -> None:
        self.env["TEST_DOWNLOAD_FAIL"] = "1"
        old = self.plugin.read_bytes()
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.plugin.read_bytes(), old)
        self.assertFalse((self.base / "executions").exists())

    def test_plugin_shadowing_is_detected_by_actual_docker_version(self) -> None:
        self.env["TEST_SHADOW_PLUGIN"] = "1"
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)

    def test_unreviewed_architecture_stops_before_download(self) -> None:
        self.shim("uname", 'case "$1" in -s) echo Linux;; -m) echo aarch64;; esac\n')
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.base / "downloads").exists())

    def test_symlink_plugin_is_not_followed(self) -> None:
        external = self.base / "external"
        external.write_text("do not overwrite")
        self.plugin.unlink()
        self.plugin.symlink_to(external)
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(external.read_text(), "do not overwrite")
        self.assertFalse((self.base / "downloads").exists())

    def test_verified_existing_binary_skips_network_but_checks_actual_lookup(self) -> None:
        self.plugin.write_bytes(self.artifact.read_bytes())
        self.plugin.chmod(0o755)
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.base / "downloads").exists())
        self.assertTrue((self.base / "executions").is_file())

    def test_environment_cannot_override_reviewed_version_or_digest(self) -> None:
        self.env["BUILDX_VERSION"] = "v0.37.0"
        self.env["BUILDX_SHA256"] = "0" * 64
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("v0.37.1 ", result.stdout)

    def test_close_version_prefix_is_rejected(self) -> None:
        self.shim("docker", "echo 'github.com/docker/buildx v0.37.10 bad'\n")
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)

    def test_higher_priority_plugin_paths_fail_before_any_execution(self) -> None:
        (self.config / "config.json").write_text(json.dumps({
            "cliPluginsExtraDirs": [str(self.base / "other-plugin")],
        }))
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.base / "downloads").exists())
        self.assertFalse((self.base / "executions").exists())

    def test_normal_registry_config_is_preserved(self) -> None:
        config = self.config / "config.json"
        original = '{"auths": {}, "cliPluginsExtraDirs": []}\n'
        config.write_text(original)
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(config.read_text(), original)

    def test_nonexecutable_verified_cache_is_repaired(self) -> None:
        self.plugin.write_bytes(self.artifact.read_bytes())
        self.plugin.chmod(0o600)
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.plugin.stat().st_mode & 0o777, 0o755)


class BuildPolicyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = workflow_text(WORKFLOW)
        cls.policy_workflow = POLICY_WORKFLOW.read_text(encoding="utf-8")
        cls.image_rescan_workflow = IMAGE_RESCAN_WORKFLOW.read_text(encoding="utf-8")
        cls.services = json.loads(SERVICES.read_text(encoding="utf-8"))
        cls.validation_targets = json.loads(
            VALIDATION_TARGETS.read_text(encoding="utf-8")
        )
        cls.readme = README.read_text(encoding="utf-8")
        cls.native_contract = json.loads(NATIVE_CONTRACT.read_text(encoding="utf-8"))
        package = NATIVE_VALIDATOR.parent / "native_node_contract"
        cls.native_validator = "\n".join(
            [NATIVE_VALIDATOR.read_text(encoding="utf-8")]
            + [path.read_text(encoding="utf-8") for path in sorted(package.glob("*.py"))]
        )
        cls.target_planner = TARGET_PLANNER.read_text(encoding="utf-8")

    def test_all_actions_are_pinned_to_full_commit_sha(self) -> None:
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/check_workflow_pins.py")],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Keep checking examples outside the workflow YAML.
        uses = re.findall(
            r"^\s*(?:-\s*)?uses:\s*([^\s#]+)",
            self.readme,
            re.MULTILINE,
        )
        for action in uses:
            with self.subTest(action=action):
                self.assertRegex(action, r"^[^@]+@[0-9a-f]{40}$")

    def test_documented_selected_actions_include_transitive_trivy_setup(self) -> None:
        """A composite action's third-party children are policy subjects too."""

        required_patterns = (
            "anchore/sbom-action@*",
            "aquasecurity/setup-trivy@3fb12ec12f41e471780db15c232d5dd185dcb514",
            "aquasecurity/trivy-action@*",
            "astral-sh/setup-uv@*",
            "bufbuild/buf-action@*",
            "docker/build-push-action@*",
            "docker/login-action@*",
            "docker/setup-buildx-action@*",
            "docker/setup-qemu-action@*",
        )
        section = self.readme.split("## Actions allowlist closure", 1)[1].split(
            "\n## ", 1
        )[0]
        documented_patterns = tuple(
            re.findall(r"(?m)^- `([^`]+)`$", section)
        )
        self.assertEqual(documented_patterns, required_patterns)
        self.assertIn("`github_owned_allowed=true`", self.readme)
        self.assertIn("`verified_allowed=false`", self.readme)

    def assert_release_go_toolchains(self, workflow: str) -> None:
        validation = re.search(
            r"(?ms)^  validate:\n(?P<body>.*?)(?=^  [a-zA-Z][a-zA-Z0-9_-]*:|\Z)",
            workflow,
        )
        self.assertIsNotNone(validation)
        assert validation is not None
        steps = re.split(r"(?m)^      - ", validation.group("body"))[1:]
        setup = [
            step for step in steps
            if re.search(r"(?m)(?:\Auses:|^        uses:) actions/setup-go@", step)
        ]
        expected = {
            "name: Set up YueBoard Go": ("yueboard", "1.27.5"),
            "name: Set up Go": ("yue-node", "1.27.5"),
        }
        self.assertCountEqual([step.splitlines()[0] for step in setup], expected)
        for step in setup:
            service, version = expected[step.splitlines()[0]]
            self.assertEqual(
                re.findall(r"(?m)^        if: (.+)$", step),
                [f"matrix.validation == '{service}'"],
            )
            self.assertEqual(
                re.findall(r"(?m)^          go-version: (.+)$", step),
                [f"'{version}'"],
            )
            self.assertEqual(re.findall(r"(?m)^          cache: (.+)$", step), ["false"])
            self.assertNotIn("go-version-file:", step)

    def test_release_go_toolchain_is_an_exact_security_patch(self) -> None:
        self.assert_release_go_toolchains(self.workflow)

        jobs = yaml.safe_load(self.workflow)["jobs"]
        for setup_name, audit_name in (("Set up YueBoard Go", "Audit YueBoard dependencies"),
                                       ("Set up Go", "Audit yue-node vendored profiles")):
            validate = next(step for step in jobs["validate"]["steps"] if step.get("name") == setup_name)
            audit = next(step for step in jobs["freshness"]["steps"] if step.get("name") == audit_name)
            self.assertEqual(audit["env"]["GOTOOLCHAIN"], "go" + validate["with"]["go-version"])
            self.assertIn('test "$(go env GOVERSION)" = "$GOTOOLCHAIN"', audit["run"].splitlines())

    def test_release_go_toolchain_rejects_wrong_service_or_version(self) -> None:
        blocks = {}
        for service, name in (("yueboard", "Set up YueBoard Go"), ("yue-node", "Set up Go")):
            match = re.search(
                rf"(?ms)^      - name: {name}\n.*?(?=^      - name:)",
                self.workflow,
            )
            self.assertIsNotNone(match)
            assert match is not None
            blocks[service] = match.group()
        board, node = blocks["yueboard"], blocks["yue-node"]
        mutations = {
            "swapped-versions": self.workflow.replace(
                board, board.replace("'1.27.5'", "'1.27.2'")
            ).replace(node, node.replace("'1.27.5'", "'1.27.2'")),
            "swapped-services": self.workflow.replace(
                board, board.replace("== 'yueboard'", "== 'yue-node'")
            ).replace(node, node.replace("== 'yue-node'", "== 'yueboard'")),
            "duplicate-setup": self.workflow.replace(board, board + node),
        }
        for service, block in blocks.items():
            condition = f"        if: matrix.validation == '{service}'\n"
            changes = {
                "missing-setup": "",
                "unconditional": block.replace(condition, ""),
                "broad-condition": block.replace(condition, condition.rstrip() + " || true\n"),
                "disabled": block.replace(condition, "        if: false\n"),
                "floating-version": re.sub(r"go-version: '[^']+'", "go-version: '1.27.x'", block),
                "version-file": re.sub(r"go-version: '[^']+'", "go-version-file: go.mod", block),
                "implicit-cache": block.replace("          cache: false\n", ""),
                "enabled-cache": block.replace("cache: false", "cache: true"),
            }
            for label, changed in changes.items():
                mutations[f"{service}-{label}"] = self.workflow.replace(block, changed)
        for label, workflow in mutations.items():
            with self.subTest(mutation=label):
                self.assertNotEqual(workflow, self.workflow)
                with self.assertRaises(AssertionError):
                    self.assert_release_go_toolchains(workflow)

    def test_local_release_never_exports_the_remote_build_cache(self) -> None:
        compute = re.search(
            r"(?ms)^      - name: Compute tags\n(?P<body>.*?)(?=^      - name:)",
            self.workflow,
        )
        build = re.search(
            r"(?ms)^      - name: Build & push\n(?P<body>.*?)(?=^      - )",
            self.workflow,
        )
        self.assertIsNotNone(compute)
        self.assertIsNotNone(build)
        assert compute is not None and build is not None
        self.assertIn(
            "RUNNER_KIND: ${{ github.event.inputs.runner || 'ubuntu-24.04' }}",
            compute.group("body"),
        )
        self.assertIn(
            '"$RUNNER_KIND" != "yue-local-release"', compute.group("body")
        )
        self.assertNotIn(
            '"${{ github.event.inputs.runner }}"', compute.group("body")
        )
        self.assertIn(
            "SERVICE: ${{ matrix.service }}",
            compute.group("body"),
        )
        self.assertIn(
            'echo "cache_to=type=gha,mode=max,scope=${SERVICE}"',
            compute.group("body"),
        )
        self.assertIn(
            "cache-to: ${{ steps.meta.outputs.cache_to }}",
            build.group("body"),
        )
        self.assertNotIn("cache-to: type=gha", build.group("body"))

    def test_manual_build_is_candidate_only_by_default(self) -> None:
        promote_input = re.search(
            r"(?ms)^\s{6}promote:\n(?P<body>(?:^\s{8}.+\n)+)",
            self.workflow,
        )
        self.assertIsNotNone(promote_input)
        assert promote_input is not None
        self.assertIn("type: boolean", promote_input.group("body"))
        self.assertIn("default: false", promote_input.group("body"))
        self.assertIn("promote=$promote", self.workflow)
        self.assertIn(
            "if: needs.plan.outputs.promote == 'true'",
            self.workflow,
        )

    def test_self_hosted_fallback_is_manual_and_opt_in(self) -> None:
        runner_input = re.search(
            r"(?ms)^\s{6}runner:\n(?P<body>(?:^\s{8}.+\n)+)",
            self.workflow,
        )
        self.assertIsNotNone(runner_input)
        assert runner_input is not None
        self.assertIn("type: choice", runner_input.group("body"))
        self.assertIn("default: ubuntu-24.04", runner_input.group("body"))
        self.assertIn("- yue-local-release", runner_input.group("body"))
        selector = (
            "fromJSON(github.event_name == 'workflow_dispatch' && "
            "github.event.inputs.runner == 'yue-local-release' && "
            "'[\"self-hosted\",\"Linux\",\"X64\",\"yue-local-release\"]' || "
            "'[\"ubuntu-24.04\"]')"
        )
        # plan, validate, freshness, validation-evidence, candidate build,
        # owned ops selection and publish. The toolchain image
        # is not a runner.
        self.assertEqual(self.workflow.count(selector), 7)
        self.assertIn(
            "`self-hosted`, `Linux`, `X64` and add `yue-local-release`.",
            self.readme,
        )
        self.assertIn("While this repository is public, do not register a persistent self-hosted runner.", self.readme)
        self.assertIn("`--ephemeral --disableupdate` runner", self.readme)
        self.assertIn("'127.0.0.1:55434:5432' || '5432:5432'", self.workflow)
        # Validate and owned-selection service ports, plus the two host e2e database URLs.
        self.assertEqual(self.workflow.count("127.0.0.1:55434"), 4)
        self.assertIn("postgres://postgres:ci@127.0.0.1", self.workflow)
        self.assertIn("postgres://postgres:ci@postgres:5432/", self.workflow)


    def test_built_markers_use_exact_source_identity_and_registry_errors_fail_closed(
        self,
    ) -> None:
        marker_start = self.workflow.index("- name: Mark this source revision as built")
        promotion_start = self.workflow.index(
            "- name: Authorize and promote verified default-branch digest"
        )
        marker_step = self.workflow[marker_start:promotion_start]
        self.assertIn("SOURCE_SHA: ${{ steps.meta.outputs.source_sha }}", marker_step)
        self.assertIn('built-${SOURCE_SHA}', marker_step)
        self.assertNotIn("SHA_SHORT", marker_step)

    def assert_promotion_uses_current_verified_digest(self, step: str) -> None:
        final_create = step[step.rindex("docker buildx imagetools create") :]
        self.assertNotIn("promotion_digest", step)
        self.assertIn(
            'promotion_tag_args=(--tag "${IMAGE}:latest")',
            step,
        )
        self.assertIn('promotion_tag_args+=(--tag "${IMAGE}:${SHA_TAG}")', step)
        self.assertIn('promotion_tag_args+=(--tag "${IMAGE}:${promoted_tag}")', step)
        self.assertIn('"${promotion_tag_args[@]}"', final_create)
        self.assertIn('"${IMAGE}@${DIGEST}"', final_create)
        self.assertNotIn('"${IMAGE}@${existing}"', final_create)
        self.assertNotIn('--tag "${IMAGE}:${SHA_TAG}"', final_create)

    def test_each_promoted_digest_gets_an_immutable_full_identity_tag(self) -> None:
        start = self.workflow.index(
            "- name: Authorize and promote verified default-branch digest"
        )
        step = self.workflow[start:]
        self.assertIn('digest_hex=${DIGEST#sha256:}', step)
        self.assertIn(
            'promoted_tag="promoted-${SOURCE_SHA}-${digest_hex}"',
            step,
        )
        self.assertIn(
            '[[ "$promoted_tag" =~ ^promoted-[0-9a-f]{40}-[0-9a-f]{64}$ ]]',
            step,
        )
        self.assertIn(
            'docker buildx imagetools inspect "${IMAGE}:${promoted_tag}"',
            step,
        )
        self.assertIn('[ "$promoted_existing" = "$DIGEST" ]', step)
        self.assertIn(
            "immutable per-digest promotion tag ${IMAGE}:${promoted_tag}",
            step,
        )
        self.assertIn(
            "could not determine immutable per-digest promotion tag state",
            step,
        )
        self.assertIn(
            'denied|unauthorized|forbidden|authentication',
            step,
        )
        # A tag that embeds the full digest is 114 characters, under OCI's
        # 128-character tag ceiling, and cannot collide by prefix.
        tag = f"promoted-{'a' * 40}-{'b' * 64}"
        self.assertEqual(len(tag), 114)
        self.assertRegex(tag, r"^promoted-[0-9a-f]{40}-[0-9a-f]{64}$")

    def test_promotion_preserves_sha_tag_and_uses_current_verified_digest(self) -> None:
        start = self.workflow.index(
            "- name: Authorize and promote verified default-branch digest"
        )
        step = self.workflow[start:]
        self.assertIn("SHA_TAG: sha-${{ steps.meta.outputs.source_sha }}", step)
        self.assertIn("build did not return a valid immutable digest", step)
        self.assertIn("could not determine immutable tag state", step)
        self.assertIn("invalid manifest digest", step)
        self.assertIn('sha_tag_error="$(mktemp "${RUNNER_TEMP}/', step)
        self.assertIn('promoted_tag_error="$(mktemp "${RUNNER_TEMP}/', step)
        self.assertIn("denied|unauthorized|forbidden|authentication", step)
        self.assertIn("cosign verify \\", step)
        self.assertIn("cosign verify-attestation \\", step)
        self.assertIn("保留 immutable tag", step)
        self.assert_promotion_uses_current_verified_digest(step)
        for gate in (
            "- name: Build & push",
            "- name: Block fixed HIGH/CRITICAL vulnerabilities (linux/amd64)",
            "- name: Validate complete platform SBOM set",
            "- name: Sign & attest image (Sigstore keyless)",
            "- name: Generate signed GitHub build provenance",
        ):
            with self.subTest(gate=gate):
                self.assertLess(self.workflow.index(gate), start)
        same_source = step[
            step.index('if [ -n "$existing_rev" ]') : step.index(
                "# Narrow the unavoidable network check/use interval"
            )
        ]
        self.assertNotIn("exit 0", same_source)

    def test_policy_rejects_old_digest_promotion_mutation(self) -> None:
        start = self.workflow.index(
            "- name: Authorize and promote verified default-branch digest"
        )
        step = self.workflow[start:]
        mutated = step.replace(
            '"${IMAGE}@${DIGEST}"',
            '"${IMAGE}@${existing}"',
            1,
        )
        self.assertNotEqual(mutated, step)
        with self.assertRaises(AssertionError):
            self.assert_promotion_uses_current_verified_digest(mutated)

    def test_build_job_permissions_are_minimal_and_explicit(self) -> None:
        build_start = self.workflow.index("  build:\n")
        strategy_start = self.workflow.index("    strategy:\n", build_start)
        build_header = self.workflow[build_start:strategy_start]
        permission_lines = re.findall(
            r"(?m)^      ([a-z-]+): (read|write)$",
            build_header,
        )
        self.assertEqual(
            permission_lines,
            [
                ("contents", "read"),
                ("packages", "write"),
                ("id-token", "write"),
                ("attestations", "write"),
            ],
        )

    def assert_sbom_gate_binds_distinct_architectures(self, workflow: str) -> None:
        verifier = (ROOT / "scripts/verify-sbom-attestations.py").read_text(
            encoding="utf-8"
        )
        self.assertEqual(workflow.count("EXPECTED_ARCHITECTURES:"), 4)
        self.assertEqual(
            workflow.count(".ci-policy/scripts/verify-sbom-attestations.py"), 3
        )
        self.assertIn("- name: Resolve exact OCI platform manifests", workflow)
        self.assertIn('.metadata.component.version == $platform_digest', workflow)
        self.assertIn('"onesyue:sbom:platform:architecture"', workflow)
        self.assertIn('"onesyue:sbom:subject:digest"', workflow)
        self.assertIn(
            'prop.get("name") == "onesyue:sbom:platform:architecture"', verifier
        )
        self.assertIn('prop.get("name") == "onesyue:sbom:subject:digest"', verifier)
        self.assertIn('"spdxjson": SPDX_DOCUMENT_PREDICATE', verifier)
        self.assertIn(
            'SPDX_DOCUMENT_PREDICATE = "https://spdx.dev/Document"',
            (ROOT / "scripts/lib/ci_constants.py").read_text(encoding="utf-8"),
        )
        self.assertIn('markers.get("onesyue:sbom:platform:digest"', verifier)
        self.assertIn('subject[0] != {"name": image', verifier)
        self.assertIn("--digest \"$DIGEST\"", workflow)
        self.assertIn("--digest \"$existing\"", workflow)
        self.assertIn("--format spdxjson", workflow)
        self.assertNotIn("EXPECTED_SBOMS", workflow)
        self.assertNotIn('length >= ${EXPECTED_SBOMS}', workflow)

    def test_sbom_gate_binds_distinct_platforms_and_subject_digest(self) -> None:
        self.assert_sbom_gate_binds_distinct_architectures(self.workflow)

    def test_sbom_count_only_regression_is_rejected(self) -> None:
        mutated = self.workflow.replace(
            "python3 .ci-policy/scripts/verify-sbom-attestations.py",
            'jq -s -e "length >= 2"',
            1,
        )
        self.assertNotEqual(mutated, self.workflow)
        with self.assertRaises(AssertionError):
            self.assert_sbom_gate_binds_distinct_architectures(mutated)

    def test_only_build_yml_can_build_or_promote_products(self) -> None:
        workflow_files = sorted(path.name for path in WORKFLOW_DIR.glob("*.y*ml"))
        self.assertEqual(
            workflow_files,
            [
                "alert-chain-deadman.yml",
                "board-visual-capture.yml",
                "build.yml",
                "ci-toolchain.yml",
                "client-core-matrix.yml",
                "gitleaks.yml",
                "hy2-probe.yml",
                "image-rescan.yml",
                "policy-ci.yml",
                "quality-ratchet.yml",
                "retention.yml",
                "weekly-scan-deadman.yml",
                "weekly-vuln-sbom.yml",
                "yueops-master-validate.yml",
                "yueops-visual-capture.yml",
            ],
        )

        gitleaks = (WORKFLOW_DIR / "gitleaks.yml").read_text(encoding="utf-8")
        gitleaks_code = "\n".join(
            line for line in gitleaks.splitlines() if not line.lstrip().startswith("#")
        )
        self.assertIn("permissions:\n  contents: read\n", gitleaks)
        self.assertIn("pull_request:", gitleaks_code)
        self.assertIn("bash scripts/scan-yueto-ci-gitleaks.sh", gitleaks_code)
        self.assertNotIn("continue-on-error", gitleaks_code)
        for forbidden in (
            "build-push-action",
            "cosign",
            "promote",
            "packages: write",
            "id-token: write",
            "secrets.",
            "--all",
            "pull_request_target",
        ):
            with self.subTest(gitleaks_forbidden=forbidden):
                self.assertNotIn(forbidden, gitleaks_code)

        report = (WORKFLOW_DIR / "quality-ratchet.yml").read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read\n", report)
        self.assertIn("continue-on-error: true", report)
        self.assertIn("bash policy/scripts/install-verified-deadcode.sh", report)
        self.assertNotIn("go install", report)
        self.assertIn(
            "python3 -m pip install --require-hashes --only-binary=:all: -r policy/requirements-quality.txt",
            report,
        )
        quality_reqs = [
            line.strip()
            for line in (ROOT / "requirements-quality.txt").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        self.assertGreaterEqual(len(quality_reqs), 4)
        for req_line in quality_reqs:
            self.assertRegex(req_line, r"^[A-Za-z0-9_.-]+==[^\s]+ --hash=sha256:[0-9a-f]{64}$")
        self.assertIn('complexity-ratchet.py target --base "$BASE"', report)
        for forbidden in ("secrets.", "packages: write", "id-token: write", "pull_request_target"):
            self.assertNotIn(forbidden, report)

        toolchain = (WORKFLOW_DIR / "ci-toolchain.yml").read_text(encoding="utf-8")
        toolchain_code = "\n".join(
            line
            for line in toolchain.splitlines()
            if not line.lstrip().startswith("#")
        )
        toolchain_top = toolchain.split("\npermissions:\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn("  contents: read", toolchain_top)
        self.assertNotIn("packages: write", toolchain_top)
        self.assertIn(
            "    permissions:\n      contents: read\n      packages: write",
            toolchain,
        )
        self.assertIn("context: .\n          file: images/yueops-ci-toolchain/Dockerfile", toolchain_code)
        self.assertTrue((ROOT / "images/yueops-ci-toolchain/Dockerfile.dockerignore").is_file())
        self.assertIn(
            "ghcr.io/onesyue/yueops-ci-toolchain:${{ github.sha }}",
            toolchain_code,
        )
        published = re.findall(r"ghcr\.io/onesyue/\S+", toolchain_code)
        self.assertTrue(published)
        for image in published:
            self.assertTrue(
                image.startswith("ghcr.io/onesyue/yueops-ci-toolchain"),
                image,
            )
        # A rebuild path filter names the installer; executing cosign or adding
        # product publication permissions remains forbidden in this workflow.
        toolchain_operations = toolchain_code.replace("      - scripts/install-cosign.sh\n", "")
        for forbidden in ("cosign", "imagetools", "promote", "id-token: write"):
            self.assertNotIn(forbidden, toolchain_operations)

        probe = (WORKFLOW_DIR / "hy2-probe.yml").read_text()
        self.assertIn("permissions:\n  contents: read\n", probe)
        for repository in ("hysteria", "quic-go"):
            self.assertRegex(probe, rf"repository: onesyue/{repository}\n          ref: [0-9a-f]{{40}}\n")
        self.assertIn("uses: actions/upload-artifact@", probe)
        for forbidden in ("packages: write", "id-token: write", "contents: write", "build-push-action", "docker push", "imagetools create", "gh release"):
            self.assertNotIn(forbidden, probe)

        matrix = (WORKFLOW_DIR / "client-core-matrix.yml").read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read\n", matrix)
        for forbidden in (
            "packages: write",
            "id-token: write",
            "contents: write",
            "build-push-action",
            "cosign",
            "promote",
            "pull_request",
        ):
            self.assertNotIn(forbidden, matrix)

        capture = (WORKFLOW_DIR / "board-visual-capture.yml").read_text()
        capture_code = "\n".join(
            line for line in capture.splitlines() if not line.lstrip().startswith("#")
        )
        self.assertIn("permissions:\n  contents: read", capture_code)
        self.assertIn('revision="$(python3 policy/scripts/validate-native-node-contract.py resolve-yueboard-ref --explicit="$YUEBOARD_CONTRACT_REF")"', capture_code)
        self.assertIn('ref: ${{ steps.source.outputs.revision }}', capture_code)
        self.assertNotIn('yueboard_contract_pin', capture_code)
        # Specs are derived from the reviewed checkout (K50), never a hand list.
        self.assertIn("'--update-snapshots=changed', *filters]", capture_code)
        self.assertIn("raise SystemExit('No screenshot specs in test/e2e/specs at this Board revision')", capture_code)
        self.assertIn("raise SystemExit(f'{spec}: incomplete Linux capture;", capture_code)
        self.assertIn("raise SystemExit('Capture produced Linux screenshots outside the selected specs')", capture_code)
        self.assertNotIn("plan-change-confirm|gift-ledger", capture_code)
        for forbidden in ("build-push-action", "imagetools create", "cosign", "promote=true", "packages: write"):
            self.assertNotIn(forbidden, capture_code)

        # The public dead-man receiver is operational control, never another
        # unattended product delivery path.
        deadman = (WORKFLOW_DIR / "alert-chain-deadman.yml").read_text(
            encoding="utf-8"
        )
        deadman_code = "\n".join(
            line
            for line in deadman.splitlines()
            if not line.lstrip().startswith("#")
        )
        self.assertNotIn("build-push-action", deadman_code)
        self.assertNotIn("imagetools create", deadman_code)
        self.assertNotIn("cosign", deadman_code)
        self.assertNotIn("promote=true", deadman_code)
        self.assertIn("permissions:\n  contents: read", deadman)

        # Nightly / hourly official validation_only against yueops master is
        # a consumer of the existing build.yml path, never a second delivery
        # path: it may dispatch and watch, but it must not build, sign, or
        # promote images itself.
        master_validate = (WORKFLOW_DIR / "yueops-master-validate.yml").read_text(
            encoding="utf-8"
        )
        master_validate_code = "\n".join(
            line
            for line in master_validate.splitlines()
            if not line.lstrip().startswith("#")
        )
        mv_top = master_validate.split("\npermissions:\n", 1)[1].split("\n\n", 1)[0]
        self.assertIn("  contents: read", mv_top)
        self.assertIn("  packages: read", mv_top)
        self.assertNotIn("actions: write", mv_top)
        self.assertIn(
            "    permissions:\n      contents: read\n      actions: write",
            master_validate,
        )
        self.assertIn("validation_only=true", master_validate_code)
        self.assertIn("promote=false", master_validate_code)
        self.assertIn("python3 scripts/flake-ledger.py", master_validate_code)
        self.assertIn('cat "$ledger_dir/ledger.md" >> "$GITHUB_STEP_SUMMARY"', master_validate_code)
        for forbidden in (
            "build-push-action",
            "imagetools create",
            "cosign",
            "promote=true",
            "packages: write",
            "id-token: write",
            "repository_dispatch",
        ):
            with self.subTest(master_validate_forbidden=forbidden):
                self.assertNotIn(forbidden, master_validate_code)

        self.assertIn(
            "Authorize and promote verified default-branch digest",
            self.workflow,
        )
        self.assertNotIn("promote.yml", self.readme)

        # Weekly retention deletes old Actions records and untagged toolchain
        # GHCR versions. It is not a product build or promote path: no
        # build-push-action, no imagetools, no cosign, no promote. packages:
        # write is only on the ghcr job so the workflow token can delete
        # untagged yueops-ci-toolchain / yueops-locale-consumer versions.
        retention = (WORKFLOW_DIR / "retention.yml").read_text(encoding="utf-8")
        retention_code = "\n".join(
            line
            for line in retention.splitlines()
            if not line.lstrip().startswith("#")
        )
        self.assertIn("permissions:\n  contents: read\n", retention)
        self.assertIn("      actions: write\n", retention)
        self.assertIn("      packages: write\n", retention)
        self.assertIn("python3 scripts/actions-retention.py", retention_code)
        self.assertIn("python3 scripts/ghcr-retention.py", retention_code)
        self.assertNotIn("vars.", retention_code)
        for forbidden in (
            "build-push-action",
            "imagetools create",
            "cosign",
            "promote",
            "id-token: write",
            "pull_request_target",
            "docker push",
            "gh release",
        ):
            with self.subTest(retention_forbidden=forbidden):
                self.assertNotIn(forbidden, retention_code)

        # The unattended scanner is a read-only consumer of promoted images,
        # never a second delivery path.
        rescan_code = "\n".join(
            line
            for line in self.image_rescan_workflow.splitlines()
            if not line.lstrip().startswith("#")
        )
        self.assertIn("permissions:\n  contents: read\n  packages: read", rescan_code)
        for forbidden in (
            "build-push-action",
            "imagetools create",
            "cosign",
            "promote=true",
            "packages: write",
            "id-token: write",
            "upload-artifact",
        ):
            with self.subTest(rescan_forbidden=forbidden):
                self.assertNotIn(forbidden, rescan_code)

        self.assertIn("push:", self.policy_workflow)
        self.assertIn("pull_request:", self.policy_workflow)
        self.assertIn("permissions:\n  contents: read", self.policy_workflow)
        policy_lower = self.policy_workflow.casefold()
        # Manual replay may clone private sources and run disposable containers.
        # The ordinary PR/push policy job remains credential-free, and neither
        # job may acquire product publication permissions or commands.
        ordinary = self.policy_workflow.split("\n  policy:\n", 1)[1].split("\n  local-replay:\n", 1)[0].casefold()
        self.assertNotIn("secrets.", ordinary)
        self.assertNotIn("docker", ordinary)
        # An isolated public job may read and run the selected validation image.
        # It has no product credentials, daemon socket, image builder or writable checkout.
        offline = yaml.safe_load(self.policy_workflow)["jobs"]["selected-toolchain"]
        self.assertEqual(offline["permissions"], {"contents": "read"})
        self.assertEqual(offline["runs-on"], "ubuntu-24.04")
        self.assertNotIn("secrets.", str(offline).lower())
        self.assertFalse(offline["steps"][0]["with"]["persist-credentials"])
        self.assertEqual(offline["steps"][-1]["run"], "bash scripts/verify-selected-toolchain.sh")
        check = (ROOT / "scripts/verify-selected-toolchain.sh").read_text()
        self.assertEqual(re.findall(r"(?m)^\s*docker\s+(\w+)", check), ["run"])
        self.assertIn("--network none --read-only", check)
        self.assertIn("--user 1001:1001", check)
        self.assertIn("dst=/work/.ci-policy,readonly", check)
        for forbidden in ("docker.sock", "--privileged", "--cap-add", "--entrypoint",
                          "GH_TOKEN", "GITHUB_TOKEN"):
            self.assertNotIn(forbidden, check)
        self.assertIn("if: github.event_name != 'workflow_dispatch'", ordinary)
        self.assertNotRegex(policy_lower, r"docker\s+(?:push|build|login)\b")
        for forbidden in (
            "repository_dispatch",
            "packages: write",
            "id-token: write",
            "actions: write",
            "cosign",
            "promote",
            "repository-dispatch",
            "ghcr.io",
            "buildx",
            "trivy",
            "push-to-registry",
            "client-payload",
            "event-type",
            "actionlint_flags",
            "-ignore",
            "shellcheck_opts",
            "sc2129",
            "sc2086",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, policy_lower)

        weekly = (WORKFLOW_DIR / "weekly-vuln-sbom.yml").read_text(encoding="utf-8")
        weekly_code = "\n".join(
            line for line in weekly.splitlines() if not line.lstrip().startswith("#")
        )
        self.assertIn("permissions:\n  contents: read", weekly_code)
        self.assertIn("actions/upload-artifact@043fb46d1a93c77aae656e7c1c64a875d1fc6a0a", weekly_code)
        for forbidden in (
            "build-push-action",
            "imagetools create",
            "cosign",
            "promote=true",
            "packages: write",
            "id-token: write",
        ):
            with self.subTest(weekly_forbidden=forbidden):
                self.assertNotIn(forbidden, weekly_code)
        self.assertNotRegex(
            self.policy_workflow,
            r"(?m)^\s+[A-Za-z-]+:\s*write\s*$",
        )

    def test_policy_ci_runs_pinned_fail_closed_policy_tooling(self) -> None:
        entry = (ROOT / "scripts/check-policy.sh").read_text()
        for command in (
            "python3 scripts/run-policy-tests.py",
            "shellcheck --severity=warning scripts/*.sh",
            "python3 -m compileall -q scripts tests",
            'bash -n "$script"',
            "actionlint .github/workflows/*.yml",
        ):
            self.assertIn(command, entry)
        required = (
            "run: scripts/check-policy.sh ci",
            "source scripts/lint-tool-versions.sh",
            "sha256sum --check --strict",
            "https://github.com/rhysd/actionlint/releases/download/",
            "--proto '=https' --tlsv1.2",
            "persist-credentials: false",
        )
        for invariant in required:
            with self.subTest(invariant=invariant):
                self.assertIn(invariant, self.policy_workflow)
        uses = re.findall(
            r"^\s*(?:-\s*)?uses:\s*([^\s#]+)",
            self.policy_workflow.split("\n  policy:\n", 1)[1].split("\n  local-replay:\n", 1)[0],
            re.MULTILINE,
        )
        self.assertEqual(
            uses,
            [
                "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                "actions/setup-python@5fda3b95a4ea91299a34e894583c3862153e4b97",
                "actions/setup-go@b7ad1dad31e06c5925ef5d2fc7ad053ef454303e",
            ],
        )
        for action in uses:
            with self.subTest(action=action):
                self.assertRegex(action, r"^[^@]+@[0-9a-f]{40}$")

    def test_runner_dependencies_are_bootstrapped_and_preflighted(self) -> None:
        required = (
            "Preflight planning dependencies",
            "ghcr.io/onesyue/yueops-ci-toolchain@sha256:",
            "Use the runner Docker daemon",
            "Preflight validation dependencies",
            "node-validation-preflight.sh dependencies",
            "YUETO_FORK_READ_TOKEN: ${{ secrets.YUETO_CI_PAT }}",
            "GIT_CONFIG_KEY_0=http.https://github.com/.extraheader \\\n",
            "            make verify-fork-tags\n",
            "board-validation-preflight.sh dependencies",
            "Require the toolchain NGINX and sing-box",
            "yueops) tools+=(docker initdb jq node npm pg_ctl postgres psql sing-box-1.14 uv)",
            "Preflight build and promotion dependencies",
            "for tool in bash curl docker envsubst git jq",
            "docker buildx version >/dev/null",
            "CGO_ENABLED: '1'",
        )
        for invariant in required:
            with self.subTest(invariant=invariant):
                self.assertIn(invariant, self.workflow)
        preflight = (ROOT / "scripts/board-validation-preflight.sh").read_text()
        self.assertIn("tools=(bash git corepack docker gcc go make node psql)", preflight)
        self.assertIn("tools+=(buf)", preflight)
        image = (ROOT / "images/yueops-ci-toolchain/Dockerfile").read_text(encoding="utf-8")
        for invariant in (
            "postgresql-18 postgresql-client-18 libpq-dev",
            "pg_config.h",
            "B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8",
            "plpgsql.so",
            "dict_snowball.so",
            "sing-box-1.14",
            "go1.27.4",
        ):
            with self.subTest(invariant=invariant):
                self.assertIn(invariant, image)
        validate = self.workflow.split("\n  validate:\n", 1)[1].split("\n  validation-evidence:\n", 1)[0]
        self.assertIn("Prepare host Board e2e tools", validate)
        self.assertIn("'board-e2e-host' || 'yueops-ci-toolchain'", validate)
        self.assertIn("'/tmp' || '/__w/_temp'", validate)
        self.assertNotIn("postgresql-18", self.workflow)
        self.assertIn("python_bin=/usr/local/bin/python3", validate)
        self.assertIn("Set up Python for host Board e2e", validate)
        self.assertIn('python_bin="$(command -v python3)"', validate)
        self.assertIn(
            "Set up Python on GitHub-hosted runner",
            self.workflow,
        )
        self.assertIn(
            "github.event_name != 'workflow_dispatch' || "
            "github.event.inputs.runner != 'yue-local-release'",
            self.workflow,
        )
        self.assertIn(
            "Validate system Python on self-hosted runner",
            self.workflow,
        )
        self.assertIn("system_python=$(command -v python3)", self.workflow)
        self.assertIn("sys.version_info[:2] != (3, 13)", self.workflow)
        self.assertIn("UV_PYTHON_DOWNLOADS: never", self.workflow)
        self.assertIn(
            'uv venv --python "$YUE_CI_PYTHON" .venv',
            self.workflow,
        )
        self.assertIn(
            'requirements_file="${RUNNER_TEMP}/ci-requirements.txt"',
            self.workflow,
        )
        self.assertNotIn("/tmp/ci-requirements.txt", self.workflow)
        hosted_setup = self.workflow.index("Set up Python on GitHub-hosted runner")
        system_check = self.workflow.index(
            "Validate system Python on self-hosted runner"
        )
        hosted_selection = self.workflow.index("Select Python on GitHub-hosted runner")
        policy_validation = self.workflow.index(
            "Validate native-node cross-repository contract"
        )
        self.assertLess(hosted_setup, policy_validation)
        self.assertLess(hosted_selection, policy_validation)
        self.assertLess(system_check, policy_validation)
        self.assertIn(
            '"$YUE_CI_PYTHON" .ci-policy/scripts/validate-native-node-contract.py',
            self.workflow,
        )
        self.assertIn(
            "short commit refs are not reproducible; pass the exact 40-hex source SHA",
            self.workflow,
        )
        self.assertIn("Go race validation requires CGO_ENABLED=1", (ROOT / "scripts/node-validation.sh").read_text())
        self.assertIn("make build", (ROOT / "scripts/node-validation.sh").read_text())
        node_start = self.workflow.index("- name: Validate yue-node")
        board_start = self.workflow.index(
            "- name: Validate YueBoard backend quality gates"
        )
        self.assertNotIn("go build ./...", self.workflow[node_start:board_start])

    def test_privileged_builder_images_are_immutable(self) -> None:
        qemu_image = (
            "mirror.gcr.io/tonistiigi/binfmt:latest@sha256:"
            "400a4873b838d1b89194d982c45e5fb3cda4593fbfd7e08a02e76b03b21166f0"
        )
        mirror = buildkit_mirror_step()
        self.assertNotIn("if", mirror)
        source = mirror["env"]["SOURCE_IMAGE"]
        self.assertRegex(source, r"\Amirror\.gcr\.io/moby/buildkit@sha256:[0-9a-f]{64}\Z")
        digest = source.split("@")[1]
        expected_image = f"image=ghcr.io/onesyue/buildkit:buildx-stable-1@{digest}"
        product_builders = []
        for workflow, job, steps in workflow_job_steps():
            for step in steps:
                if not step.get("uses", "").startswith("docker/setup-buildx-action@"):
                    continue
                with self.subTest(workflow=workflow, job=job, step=step.get("name")):
                    options = step.get("with", {})
                    self.assertEqual(options.get("driver-opts"), expected_image)
                    if workflow == WORKFLOW.name and job in ("build", "publish"):
                        product_builders.append(job)
                        self.assertIn('[registry."docker.io"]\n  mirrors = ["mirror.gcr.io"]',
                                      options["buildkitd-config-inline"])
        self.assertCountEqual(product_builders, ["build", "publish"])
        self.assertIn(f"image: {qemu_image}", self.workflow)
        self.assertNotRegex(
            self.workflow,
            r"(?m)^\s+image:\s+(?:docker\.io/)?tonistiigi/binfmt:[^@\s]+\s*$",
        )
        self.assertNotRegex(
            self.workflow,
            r"(?m)^\s+driver-opts:\s+image=moby/buildkit:[^@\s]+\s*$",
        )

    def test_buildkit_mirror_skips_only_a_verified_tag_and_checks_the_copy(self) -> None:
        script = buildkit_mirror_step()["run"]
        pinned_index = "pinned fixture index"
        digest = hashlib.sha256(pinned_index.encode()).hexdigest()
        source = f"mirror.gcr.io/moby/buildkit@sha256:{digest}"
        tag = "ghcr.io/onesyue/buildkit:buildx-stable-1"
        inspect = f"buildx imagetools inspect --raw {tag}"
        create = f"buildx imagetools create --tag {tag} {source}"
        docker_stub = r"""
            docker() {
              printf '%s\n' "$*" >> calls
              case "$3" in
                inspect)
                  if [[ -f copied ]]; then index=$AFTER; else index=$BEFORE; fi
                  [[ -n "$index" ]] && printf '%s' "$index"
                  ;;
                create)
                  [[ "$COPY_RESULT" == 0 ]] && touch copied
                  ;;
                *) return 1 ;;
              esac
            }
        """
        copy_calls = [inspect, create, inspect]
        cases = (
            ("matching tag", pinned_index, "", 0, 0, [inspect]),
            ("drifted tag", "old index", pinned_index, 0, 0, copy_calls),
            ("missing tag", "", pinned_index, 0, 0, copy_calls),
            ("copy failed", "old index", "", 1, 1, [inspect, create]),
            ("readback failed", "old index", "", 0, 1, copy_calls),
            ("readback mismatch", "old index", "wrong index", 0, 1, copy_calls),
        )
        for name, before, after, copy_result, status, calls in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                result = subprocess.run(
                    ["bash", "-c", docker_stub + script], cwd=tmp, capture_output=True, text=True,
                    env={**os.environ, "SOURCE_IMAGE": source, "BEFORE": before, "AFTER": after,
                         "COPY_RESULT": str(copy_result)},
                )
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertEqual((Path(tmp) / "calls").read_text().splitlines(), calls)

    def test_ghcr_login_precedes_buildx_setup_in_every_job(self) -> None:
        for workflow, job, steps in workflow_job_steps():
            logged_in = False
            for step in steps:
                action = step.get("uses", "")
                if action.startswith("docker/login-action@"):
                    options = step.get("with", {})
                    if ("if" not in step and options.get("registry") == "ghcr.io"
                            and (options.get("username") or "").strip()
                            and (options.get("password") or "").strip()
                            and not options.get("logout")):
                        logged_in = True
                if action.startswith("docker/setup-buildx-action@"):
                    with self.subTest(workflow=workflow, job=job):
                        self.assertTrue(logged_in, "Buildx setup requires a prior GHCR login")

    def test_promotion_is_bound_to_trusted_default_branch_input_gate(self) -> None:
        # P2 #11 (2026-09-24): "still exact default-branch HEAD" became "on the default
        # branch + this image's inputs identical to HEAD + not older than :latest",
        # re-checked immediately before the tags move (tests/test_skip_and_source_gates.py
        # drives the gate itself).
        required = (
            r"^onesyue/[A-Za-z0-9._-]+$",
            r"^[0-9a-f]{40}$",
            "unsupported event for image build",
            "https://api.github.com/repos/${SOURCE_REPO}",
            "python3 .ci-policy/scripts/promote-source-gate.py",
            '--branch "$default_branch"',
            "source default branch moved during promotion authorization",
            "Authorize and promote verified default-branch digest",
        )
        for invariant in required:
            with self.subTest(invariant=invariant):
                self.assertIn(invariant, self.workflow)
        code = "\n".join(
            line for line in self.workflow.splitlines()
            if not line.lstrip().startswith("#")
        )
        self.assertNotIn("repository_dispatch", code)
        self.assertNotIn("client_payload", code)
        self.assertNotIn("DISPATCH_PROMOTE", code)
        self.assertNotIn("DISPATCH_REF", code)

    def test_yueboard_promotion_uses_computed_checks_not_pin_equality(self) -> None:
        classifier_start = self.workflow.index(
            "- name: Classify YueBoard reviewed-pin authorization"
        )
        validation_start = self.workflow.index(
            "- name: Validate native-node cross-repository contract"
        )
        preflight_start = self.workflow.index(
            "- name: Preflight validation dependencies"
        )
        self.assertLess(preflight_start, classifier_start)
        self.assertLess(classifier_start, validation_start)
        classifier = self.workflow[classifier_start:validation_start]
        self.assertIn("if: matrix.validation == 'yueboard'", classifier)
        self.assertIn("PROMOTE: ${{ needs.plan.outputs.promote }}", classifier)
        self.assertIn("board-validation-preflight.sh contract", classifier)
        preflight = (ROOT / "scripts/board-validation-preflight.sh").read_text()
        self.assertIn('verify-yueboard-commit.py', preflight)
        self.assertIn('authorize-yueboard-promotion.sh', preflight)
        self.assertIn("PROMOTED_BOARD_REF: ${{ needs.plan.outputs.promoted_board_ref }}", classifier)
        self.assertIn('"$source_sha" "$PROMOTED_BOARD_REF" "$PROMOTE"', preflight)
        self.assertNotIn('yueboard_contract_pin', preflight)
        self.assertIn("authorize-yueboard-build-plan.sh", self.workflow)
        self.assertIn("board_source_sha", self.workflow)
        self.assertIn("encoded_board_ref", self.workflow)
        self.assertIn("$ref | @uri", self.workflow)
        plan_authorization = self.workflow.index(
            "bash scripts/authorize-yueboard-build-plan.sh"
        )
        published_matrix = self.workflow.index(
            'matrix="$(jq -c \'.matrix\' <<<"$target_plan")"'
        )
        self.assertLess(plan_authorization, published_matrix)
        build_job = self.workflow.index("\n  build:\n")
        self.assertIn(
            "if: needs.plan.outputs.has_builds == 'true'",
            self.workflow[build_job:],
        )

        promotion_start = self.workflow.index(
            "- name: Authorize and promote verified default-branch digest"
        )
        promotion = self.workflow[promotion_start:]
        self.assertIn("VALIDATION_KIND: ${{ matrix.validation }}", promotion)
        self.assertIn('if [ "$VALIDATION_KIND" = yueboard ]', promotion)
        self.assertIn("verify-yueboard-commit.py", promotion)
        self.assertNotIn("yueboard_contract_pin", promotion)
        self.assertIn(
            '"$SOURCE_SHA" "" true',
            promotion,
        )
        self.assertEqual(
            self.workflow.count(".ci-policy/scripts/authorize-yueboard-promotion.sh"),
            1,
        )
        self.assertIn("non-promotable", self.readme)
        self.assertIn("yueboard_contract_pin", self.readme)

    def test_yueboard_pin_is_informational_for_any_commit(self) -> None:
        reviewed = "a" * 40
        other = "b" * 40

        exact = subprocess.run(
            ["bash", str(YUEBOARD_AUTHORIZER), reviewed, reviewed, "true"],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(exact.returncode, 0, exact.stderr)
        self.assertIn("promotable=true requested=true", exact.stdout)

        different = subprocess.run(
            ["bash", str(YUEBOARD_AUTHORIZER), other, reviewed, "true"],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(different.returncode, 0, different.stderr)
        self.assertIn("promotable=true requested=true", different.stdout)
        self.assertIn("informational", different.stdout)
        self.assertNotIn("exact reviewed native contract pin", different.stdout + different.stderr)

        validation_only = subprocess.run(
            ["bash", str(YUEBOARD_AUTHORIZER), other, reviewed, "false"],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(validation_only.returncode, 0, validation_only.stderr)
        self.assertIn("validation-only source is non-promotable", validation_only.stdout)
        self.assertIn("no registry write is authorized", validation_only.stdout)

        ignored = subprocess.run(
            ["bash", str(YUEBOARD_AUTHORIZER), other, "not-a-sha", "true"],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(ignored.returncode, 0, ignored.stderr)
        self.assertIn("not a 40-hex commit", ignored.stderr)

        malformed = subprocess.run(
            ["bash", str(YUEBOARD_AUTHORIZER), "main", reviewed, "true"],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(malformed.returncode, 2)
        self.assertIn("exact lowercase 40-hex", malformed.stderr)

    def test_unpinned_yueboard_plan_is_validation_only_and_never_writes_registry(
        self,
    ) -> None:
        reviewed = "a" * 40
        unreviewed = "b" * 40
        base_plan = {
            "matrix": [
                {
                    "service": "yueboard",
                    "group": "yueboard",
                    "repo": "onesyue/yueboard",
                    "ref": "master",
                    "validation": "yueboard",
                    "context": ".",
                    "dockerfile": "Dockerfile",
                    "platforms": "linux/amd64,linux/arm64",
                }
            ],
            "validation_matrix": [
                {
                    "repo": "onesyue/yueboard",
                    "ref": "master",
                    "validation": "yueboard",
                }
            ],
            "has_builds": True,
        }

        validation_only = subprocess.run(
            [
                "bash",
                str(YUEBOARD_PLAN_AUTHORIZER),
                reviewed,
                unreviewed,
                "false",
            ],
            cwd=ROOT,
            input=json.dumps(base_plan),
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(validation_only.returncode, 0, validation_only.stderr)
        plan = json.loads(validation_only.stdout)
        self.assertTrue(plan["has_builds"])
        self.assertEqual(len(plan["matrix"]), 1)
        self.assertEqual(plan["matrix"][0]["ref"], unreviewed)
        self.assertEqual(plan["validation_matrix"][0]["ref"], unreviewed)
        self.assertIn("does not gate image builds", validation_only.stderr)
        self.assertNotIn("refusing YueBoard promotion", validation_only.stderr)

        pinned = subprocess.run(
            [
                "bash",
                str(YUEBOARD_PLAN_AUTHORIZER),
                reviewed,
                reviewed,
                "false",
            ],
            cwd=ROOT,
            input=json.dumps(base_plan),
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(pinned.returncode, 0, pinned.stderr)
        pinned_plan = json.loads(pinned.stdout)
        self.assertTrue(pinned_plan["has_builds"])
        self.assertEqual(len(pinned_plan["matrix"]), 1)
        self.assertEqual(pinned_plan["matrix"][0]["ref"], reviewed)
        self.assertEqual(pinned_plan["validation_matrix"][0]["ref"], reviewed)

        promoted = subprocess.run(
            [
                "bash",
                str(YUEBOARD_PLAN_AUTHORIZER),
                reviewed,
                unreviewed,
                "true",
            ],
            cwd=ROOT,
            input=json.dumps(base_plan),
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(promoted.returncode, 0, promoted.stderr)
        promoted_plan = json.loads(promoted.stdout)
        self.assertTrue(promoted_plan["has_builds"])
        self.assertEqual(promoted_plan["matrix"][0]["ref"], unreviewed)
        self.assertNotIn("refusing YueBoard promotion", promoted.stderr)

        malformed = subprocess.run(
            [
                "bash",
                str(YUEBOARD_PLAN_AUTHORIZER),
                reviewed,
                "main",
                "false",
            ],
            cwd=ROOT,
            input=json.dumps(base_plan),
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(malformed.returncode, 2)
        self.assertEqual(malformed.stdout, "")

    def test_source_and_image_security_gates_are_present(self) -> None:
        required = (
            ".ci-policy/scripts/board-validation.sh",
            "scripts/security_scan.sh --json",
            "pip-audit",
            "working-directory: frontend",
            "working-directory: telegram-bot/yue/miniapp",
            "scripts/npm-audit-gate.py",
            "squawk/releases/download/v${SQUAWK_VERSION}/squawk-linux-x64",
            'test "$("$squawk_bin" --version)" = "squawk $SQUAWK_VERSION"',
            "aquasecurity/trivy-action@",
            "run: bash .ci-policy/scripts/install-cosign.sh",
            # >= v3.1.3: GHSA-fx35-mq7g-6g98 (2026-08-06, High 7.4) — a legacy
            # JSON bundle with a bare public key in `cert` made verify-blob*
            # skip CheckCertificatePolicy and print "Verified OK" while
            # ignoring --certificate-identity. Image verify/verify-attestation
            # (what this pipeline uses) are unaffected; pinned forward anyway
            # because the whole chain rests on cosign really checking identity.
            "# >= v3.1.3",
            "source .ci-policy/scripts/ci-retry.sh",
            'keyless_cosign sign "${IMAGE}@${DIGEST}"',
            "keyless_cosign attest",
            'ATTESTATIONS=$(verify_cosign verify-attestation',
            'SPDX_ATTESTATIONS=$(verify_cosign verify-attestation',
            "actions/attest-build-provenance@",
        )
        for gate in required:
            with self.subTest(gate=gate):
                self.assertIn(gate, self.workflow)
        self.assertIn("bash scripts/check-vulnerabilities.sh", self.workflow.split("\n  freshness:\n")[1])
        self.assertNotIn("npm install --global squawk", self.workflow)
        self.assertIn('board-validation-output.py', self.workflow)
        frontend = (ROOT / 'scripts/board-validation.sh').read_text()
        self.assertIn('FRONTEND_LAYOUT=workspace', frontend)
        self.assertIn('corepack install --global "$root_pm"', frontend)
        self.assertNotIn('layout=legacy', frontend)
        self.assertNotIn('corepack install --global "$web_pm"', frontend)
        self.assertNotIn('[ "$web_pm" = "$admin_pm" ]', frontend)

    def test_yueboard_central_release_matches_source_quality_contract(self) -> None:
        """Private Actions being frozen must not weaken the release proof."""

        backend_start = self.workflow.index(
            "- name: Validate YueBoard backend quality gates"
        )
        race_start = self.workflow.index(
            "- name: Validate YueBoard race"
        )
        integration_start = self.workflow.index(
            "- name: Validate YueBoard PostgreSQL integration"
        )
        clean_start = self.workflow.index(
            "- name: Validate YueBoard clean PostgreSQL lifecycle"
        )
        frontend_start = self.workflow.index("- name: Validate yueboard frontends")
        design_start = self.workflow.index(
            "- name: Validate YueBoard responsive and design contracts"
        )
        yueops_start = self.workflow.index("- name: Install yueops dependencies")

        backend = self.workflow[backend_start:race_start]
        executor = (ROOT / "scripts" / "board-validation.sh").read_text()
        self.assertIn("board-validation.sh quality", backend)
        for gate in (
            "go build ./...",
            "gofmt -l",
            "make check-generated",
            "go vet ./...",
            "scripts/ci/check-server-error-logging.sh",
            'bash "$policy/scripts/install-board-quality-tools.sh"',
            "golangci-lint run --timeout=6m ./...",
            "go test ./...",
        ):
            with self.subTest(backend_gate=gate):
                self.assertIn(gate, executor)
        self.assertIn("export CGO_ENABLED=1", executor)
        self.assertNotIn("CGO_ENABLED:", backend)

        self.assertIn("scripts/ci/proto-gate.sh", executor)
        self.assertIn("bufbuild/buf-action@", self.workflow)
        self.assertNotIn("bufbuild/buf-setup-action@", self.workflow)
        self.assertIn("version: '1.72.0'", self.workflow)

        integration = self.workflow[integration_start:frontend_start]
        runner = (ROOT / "scripts" / "validate-yueboard-postgres.py").read_text()
        for package in (
            "./internal/modules/order",
            "./internal/modules/emby",
            "./internal/modules/handoff",
            "./internal/platform/deviceidentity",
            "./internal/modules/nodesync",
            "./internal/modules/statcron",
            "./internal/modules/subscribe",
            "./internal/modules/remindmailcron",
            "./internal/modules/usagepolicy",
        ):
            with self.subTest(integration_package=package):
                self.assertIn(package, runner)
        self.assertIn("validate-yueboard-postgres.py", executor)
        self.assertIn("board-validation.sh postgres", integration)
        self.assertIn("board-validation.sh migration", integration)
        self.assertNotIn("go test ./...", integration)

        module_start = self.workflow.index("- name: Validate YueBoard PostgreSQL module and migration integration")
        clean = self.workflow[clean_start:module_start]
        self.assertIn("yueboard_clean_gate", clean)
        self.assertIn("board-validation.sh postgres-clean", clean)
        self.assertIn("scripts/ci/clean-pg-gate.sh", executor)
        self.assertNotIn("/yueboard_test", clean)

        frontend_wiring = self.workflow[frontend_start:design_start]
        self.assertIn('board-validation-output.py', frontend_wiring)
        frontend = executor.rsplit('case "$role:$frontend_phase" in', 1)[1]
        # Workspace layout only: one root install, both embedded dists.
        self.assertIn("FRONTEND_LAYOUT=workspace", executor)
        self.assertNotIn("layout=legacy", executor)
        self.assertNotIn("pnpm --dir web install", executor)
        self.assertNotIn("pnpm --dir web-admin", executor)
        self.assertEqual(frontend.count("node scripts/verify-dist.mjs dist"), 2)
        self.assertIn("require_workspace", frontend)
        self.assertIn("pnpm install --frozen-lockfile --ignore-scripts\n", frontend)
        self.assertIn('emit_frontend_result "layout=$FRONTEND_LAYOUT"', frontend)
        self.assertIn("pnpm --filter yueboard-web --filter yueboard-web-admin run build", frontend)
        workspace_only = "steps.board_frontend.outputs.layout == 'workspace'"
        for stage, phase, gate in (
            ("Validate YueBoard frontend lint", "frontends:lint)", "pnpm run lint"),
            ("Validate YueBoard component tests", "components:test)", "pnpm run test:components"),
            ("Validate YueBoard end-to-end suite", "e2e:test)", "pnpm --dir test/e2e test"),
        ):
            wiring = frontend_wiring.split('- name: ' + stage, 1)[1].split('\n      - name:', 1)[0]
            self.assertIn(workspace_only, wiring)
            body = frontend.split(phase, 1)[1].split('        ;;', 1)[0]
            self.assertIn("::error::YueBoard workspace layout is missing", body)
            self.assertIn(gate, body)
        e2e = frontend.split('e2e:test)', 1)[1].split('        ;;', 1)[0]
        self.assertIn("-name '*-linux.png'", e2e)
        self.assertIn("::error::YueBoard release requires committed Linux visual baselines", e2e)
        self.assertIn("test --update-snapshots=none", e2e)
        self.assertNotIn("visual=bootstrapped", e2e)
        self.assertIn("YUEBOARD_E2E_ALLOW_RESET: YES_I_UNDERSTAND_THIS_DATABASE_IS_DISPOSABLE", frontend_wiring)
        design = frontend.split('frontends:design)', 1)[1]
        for script in (
            "scripts/ci/verify-responsive.mjs",
            "scripts/ci/verify-design-tokens.mjs",
            "scripts/ci/verify-page-consistency.mjs",
        ):
            with self.subTest(design_gate=script):
                self.assertIn(script, design)


    def test_yueboard_validation_roles_keep_migration_reset_off_quality(self) -> None:
        exact_ref = "c" * 40
        result = subprocess.run(
            ["bash", str(TARGET_PLANNER), "yueboard", exact_ref],
            cwd=ROOT, check=True, capture_output=True, text=True,
        )
        plan = json.loads(result.stdout)
        roles = ["quality", "race", "postgres", "migration", "e2e", "components", "frontends"]
        self.assertEqual(
            [(entry["validation"], entry["board_role"], entry["ref"])
             for entry in plan["validation_matrix"]],
            [("yueboard", role, exact_ref) for role in roles],
        )
        promoted = subprocess.run(
            ["bash", str(YUEBOARD_PLAN_AUTHORIZER), exact_ref, exact_ref, "true"],
            cwd=ROOT, input=result.stdout, check=False, capture_output=True, text=True,
        )
        self.assertEqual(promoted.returncode, 0, promoted.stderr)
        authorized = json.loads(promoted.stdout)
        self.assertEqual(
            [(entry["board_role"], entry["ref"]) for entry in authorized["validation_matrix"]],
            [(role, exact_ref) for role in roles],
        )
        self.assertEqual(len(authorized["matrix"]), 1)
        self.assertIn("1|7)", self.workflow)
        buf_setup = self.workflow[
            self.workflow.index("- name: Set up Buf for YueBoard protocol compatibility"):
            self.workflow.index("- name: Restore npm cache (yueops frontends)")
        ]
        self.assertIn("matrix.validation == 'yueboard'", buf_setup)
        self.assertIn("matrix.board_role != 'components'", buf_setup)
        self.assertIn("matrix.board_role != 'frontends'", buf_setup)
        self.assertNotIn("matrix.board_role == 'quality'", buf_setup)
        quality = self.workflow[
            self.workflow.index("- name: Validate YueBoard backend quality gates"):
            self.workflow.index("- name: Validate YueBoard race")
        ]
        self.assertIn("matrix.board_role == 'quality'", quality)
        self.assertIn("board-validation.sh quality", quality)
        executor = (ROOT / "scripts" / "board-validation.sh").read_text()
        quality_body, race_body = executor.split("  race)\n")
        self.assertIn("go test ./...", quality_body)
        self.assertNotIn("go test -race", quality_body)
        self.assertNotIn("go run ", quality_body)
        race = self.workflow[
            self.workflow.index("- name: Validate YueBoard race"):
            self.workflow.index("- name: Configure YueBoard PostgreSQL lock diagnostics")
        ]
        self.assertIn("matrix.board_role == 'race'", race)
        self.assertIn("board-validation.sh race", race)
        self.assertIn("go test -race ./...", race_body)
        self.assertIn("CGO_ENABLED: '1'", race)
        self.assertNotIn("govulncheck", race_body)
        tools = (ROOT / "scripts" / "install-board-quality-tools.sh").read_text()
        self.assertIn("install-verified-govulncheck.sh", tools)
        self.assertNotIn("go install", tools)
        self.assertIn("golangci-lint-${GOLANGCI_LINT_VERSION}-linux-amd64.tar.gz", tools)
        self.assertIn(
            "$GOLANGCI_LINT_SHA256",
            tools,
        )
        self.assertNotIn("go run ", tools)
        self.assertNotIn("YUEBOARD_MIGRATION_TEST_ALLOW_RESET", quality)
        self.assertNotIn("YUEBOARD_MIGRATION_TEST_ALLOW_RESET", quality_body)
        mutated = quality_body.replace(
            "go test ./...",
            "go test ./...\n          YUEBOARD_MIGRATION_TEST_ALLOW_RESET: YES_I_UNDERSTAND_THIS_DATABASE_IS_DISPOSABLE",
            1,
        )
        with self.assertRaises(AssertionError):
            self.assertNotIn("YUEBOARD_MIGRATION_TEST_ALLOW_RESET", mutated)
        migration = self.workflow[
            self.workflow.index("- name: Validate YueBoard PostgreSQL module and migration integration"):
            self.workflow.index("- name: Validate yueboard frontends")
        ]
        self.assertIn("matrix.board_role == 'migration'", migration)
        self.assertNotIn("--phase domain", migration)
        self.assertIn("YUEBOARD_MIGRATION_TEST_ALLOW_RESET: YES_I_UNDERSTAND_THIS_DATABASE_IS_DISPOSABLE", migration)
        postgres = self.workflow[
            self.workflow.index("- name: Validate YueBoard PostgreSQL integration"):
            self.workflow.index("- name: Validate YueBoard clean PostgreSQL lifecycle")
        ]
        self.assertIn("matrix.board_role == 'postgres'", postgres)
        self.assertNotIn("matrix.board_role == 'migration'", postgres)
        self.assertNotIn("YUEBOARD_MIGRATION_TEST_ALLOW_RESET", postgres)
    def assert_release_jobs_are_bounded(self, workflow: str) -> None:
        """Every release job carries an explicit timeout and a UTC clock.

        The Actions default is 360 minutes: a wedged validate or build job
        would hold its concurrency group, and with it the release, for six
        hours while looking merely "in progress". Time-dependent tests must
        also run under one clock everywhere (hosted runners are UTC, the
        manual self-hosted release runner and +08 workstations are not) so
        that a locally green gauntlet is evidence for the central gate.
        """

        for job in ("plan", "validate", "validation-evidence", "build", "publish"):
            header = re.search(
                rf"(?ms)^  {job}:\n(?P<body>.*?)^    steps:\n", workflow
            )
            self.assertIsNotNone(header, job)
            assert header is not None
            self.assertRegex(
                header.group("body"), r"(?m)^    timeout-minutes: [1-9][0-9]*$", job
            )
        validate = re.search(r"(?ms)^  validate:\n(?P<body>.*?)^    steps:\n", workflow)
        assert validate is not None
        self.assertIn("\n    env:\n      TZ: UTC\n", validate.group("body"))
        for name in ("Validate yueops backend", "Execute owned Ops pytest selection"):
            yueops = re.search(
                rf"(?ms)^      - name: {name}\n(?P<body>.*?)(?=^      - name:)",
                workflow,
            )
            self.assertIsNotNone(yueops)
            assert yueops is not None
            self.assertIn("PYTEST_ADDOPTS: --durations=25", yueops.group("body"))

    def test_release_jobs_have_bounded_timeouts_and_utc_clock(self) -> None:
        self.assert_release_jobs_are_bounded(self.workflow)
        self.assertRegex(
            self.image_rescan_workflow,
            r"(?ms)^  plan:\n(?:(?!^    steps:).)*?^    timeout-minutes: [1-9][0-9]*\n",
        )

    def test_unbounded_release_job_is_rejected(self) -> None:
        """Deletion mutation: removing any single bound must turn the guard red."""

        for job in ("plan", "validate", "validation-evidence", "build", "publish"):
            with self.subTest(job=job):
                mutated = re.sub(
                    rf"(?ms)(^  {job}:\n.*?)^    timeout-minutes: [0-9]+\n",
                    r"\1",
                    self.workflow,
                    count=1,
                )
                self.assertNotEqual(mutated, self.workflow)
                with self.assertRaises(AssertionError):
                    self.assert_release_jobs_are_bounded(mutated)
        for removed in ("\n    env:\n      TZ: UTC\n", "          PYTEST_ADDOPTS: --durations=25\n"):
            with self.subTest(removed=removed.strip()):
                mutated = self.workflow.replace(removed, "\n" if removed.startswith("\n") else "", 1)
                self.assertNotEqual(mutated, self.workflow)
                with self.assertRaises(AssertionError):
                    self.assert_release_jobs_are_bounded(mutated)

    def test_trivy_is_current_and_promoted_images_are_rescanned_by_digest(self) -> None:
        # C6: the Trivy version lives in the sha256-pinned installer, and no
        # trivy-action call may run its own setup (tests/test_hardening_20260927.py).
        self.assertNotIn("version: v0.74.0", self.workflow)
        self.assertIn(
            "readonly TRIVY_VERSION='0.74.0'",
            (ROOT / "scripts" / "install-verified-trivy.sh").read_text(),
        )
        scan = self.image_rescan_workflow
        self.assertIn("schedule:", scan)
        self.assertIn("workflow_dispatch:", scan)
        # C5: the scan set is planned from services.json + promotion markers.
        self.assertIn("python3 scripts/plan-rescan-targets.py", scan)
        self.assertIn(
            'platforms = service["platforms"].split(",")',
            (ROOT / "scripts" / "plan-rescan-targets.py").read_text(),
        )
        self.assertIn("docker buildx imagetools inspect", scan)
        self.assertIn(".manifest.digest", scan)
        self.assertIn('image_ref=${IMAGE}@${digest}', scan)
        self.assertIn("TRIVY_PLATFORM: ${{ matrix.platform }}", scan)
        self.assertIn("image-ref: ${{ steps.resolve.outputs.image_ref }}", scan)
        self.assertIn("skip-setup-trivy: true", scan)
        self.assertIn("trivyignores: .trivyignore", scan)
        self.assertNotIn("repository: onesyue/", scan)

        expected_pairs = {
            (service["service"], platform)
            for service in self.services
            for platform in service["platforms"].split(",")
        }
        # Five product images (yue-node and yueboard are two platforms each).
        # The four ui-* static units were retired (负责人 AX03-A, 2026-10-30):
        # frontends ship inside their backend images, so nothing to rescan.
        self.assertEqual(len(expected_pairs), 7)

    def test_yueops_reports_are_unique_runner_temp_files(self) -> None:
        backend_start = self.workflow.index("- name: Validate yueops backend")
        frontend_start = self.workflow.index("- name: Validate yueops frontend")
        backend_step = self.workflow[backend_start:frontend_start]

        self.assertIn(
            'security_report=$(mktemp "${RUNNER_TEMP:?}/security-scan.',
            backend_step,
        )
        audit_step = self.workflow.split("- name: Audit YueOps locked Python dependencies", 1)[1]
        self.assertIn(
            'python_lock_audit=$(mktemp "${RUNNER_TEMP:?}/python-lock-audit.',
            audit_step,
        )
        self.assertIn("trap cleanup_reports EXIT", audit_step)
        self.assertNotIn("/tmp/security-scan.json", backend_step)
        self.assertNotIn("/tmp/python-lock-audit.txt", backend_step)

    def test_yueops_npm_audit_policy_is_owned_by_the_checked_out_source(self) -> None:
        step = self.workflow.split("- name: Audit YueOps frontend and mini app", 1)[1].split("- name:", 1)[0]
        self.assertIn('audit_gate="$GITHUB_WORKSPACE/scripts/npm-audit-gate.py"', step)
        self.assertIn('[ -f "$audit_gate" ] || {', step)
        for project in ("frontend", "telegram-bot/yue/miniapp"):
            self.assertIn(f'"$YUE_CI_PYTHON" "$audit_gate" "$GITHUB_WORKSPACE/{project}"', step)
        self.assertNotIn("GHSA-", step)
        self.assertNotIn("npm audit --", step)

    def test_central_release_runs_the_miniapp_source_linter(self) -> None:
        install_start = self.workflow.index("- name: Install yueops dependencies")
        backend_start = self.workflow.index("- name: Validate yueops backend")
        miniapp_start = self.workflow.index("- name: Validate Yue mini app")
        migration_start = self.workflow.index(
            "- name: Lint changed YueOps SQL migrations"
        )
        install_step = self.workflow[install_start:backend_start]
        miniapp_step = self.workflow[miniapp_start:migration_start]

        locked_install = "npm --prefix telegram-bot/yue/miniapp ci"
        self.assertIn(locked_install, install_step)
        # 2026-08-31: the backend suite runs through the repo-owned parallel
        # runner (shared with the local gauntlet) instead of a bare pytest.
        self.assertLess(
            self.workflow.index(locked_install),
            self.workflow.index("bash scripts/run-pytest-parallel.sh"),
        )
        self.assertIn("working-directory: telegram-bot/yue/miniapp", miniapp_step)
        self.assertIn("npm run lint", miniapp_step)
        self.assertIn("npm run build", miniapp_step)
        self.assertLess(
            miniapp_step.index("npm run lint"), miniapp_step.index("npm run build")
        )

    def test_yueops_tests_do_not_override_the_isolated_database_fixture(self) -> None:
        self.assertNotIn("DATABASE_URL: ''", self.workflow)

    def test_yue_node_and_yueops_use_the_resolved_yueboard_contract(self) -> None:
        self.assertIn(
            "Checkout the YueBoard commit named by the Node plan",
            self.workflow,
        )
        checkout_start = self.workflow.index(
            "- name: Checkout the YueBoard commit named by the Node plan"
        )
        checkout_end = self.workflow.index(
            "- name: Verify YueBoard checkout matches the Node plan"
        )
        checkout_step = self.workflow[checkout_start:checkout_end]
        self.assertIn("if: matrix.validation == 'yue-node'\n", checkout_step)
        self.assertNotIn("yueops", checkout_step)
        self.assertIn('ref: ${{ matrix.node_board_ref }}', checkout_step)
        self.assertNotIn('needs.plan.outputs.yueboard_contract_ref', checkout_step)
        resolve_start = self.workflow.index("- name: Resolve sibling lock")
        resolve_end = checkout_start
        resolve_step = self.workflow[resolve_start:resolve_end]
        self.assertNotIn("matrix.validation == 'yue-node'", resolve_step)
        self.assertLess(resolve_start, checkout_start)
        verify_start = checkout_end
        # Ops rows follow the signed plan, not the lock (tests/test_board_from_signed_plan.py).
        verify_end = self.workflow.index("- name: Resolve the YueBoard commit the signed Ops plan names")
        verify_step = self.workflow[verify_start:verify_end]
        self.assertIn('PLANNED_YUEBOARD: ${{ matrix.node_board_ref }}', verify_step)
        self.assertIn('echo "checked out YueBoard SHA=${actual}"', verify_step)
        self.assertIn('differs from the Node plan', verify_step)
        self.assertIn('yueboard_contract_ref: ${{ steps.plan.outputs.yueboard_contract_ref }}', self.workflow)
        self.assertIn('resolve-yueboard-ref --explicit="$YUEBOARD_CONTRACT_REF"', self.workflow)
        self.assertNotIn('yueboard_contract_pin', self.workflow)
        self.assertNotIn('yueboard_policy_pin', self.workflow)
        self.assertIn("verify-yueboard-commit.py", self.workflow)
        self.assertIn(
            'echo "yueboard_contract_ref=$yueboard_contract_ref"',
            self.workflow,
        )
        self.assertIn(
            'export YUEBOARD_REPO_PATH="$PWD/.ci-yueboard"',
            self.workflow,
        )
        self.assertIn(
            "--yueboard-contract-source .ci-yueboard",
            self.workflow,
        )
        validation_start = self.workflow.index(
            "- name: Validate native-node cross-repository contract"
        )
        self.assertLess(checkout_start, validation_start)
        validation_step = self.workflow[
            validation_start : self.workflow.index(
                "- name: Validate yue-node", validation_start
            )
        ]
        self.assertIn("matrix.validation == 'yue-node'", validation_step)
        self.assertIn("matrix.validation == 'yueops'", validation_step)
        self.assertIn("validate_canonical_proto_mirror", self.native_validator)
        self.assertIn(
            "yue-node validation requires the separately checked-out",
            self.native_validator,
        )
        self.assertIn(
            "admitted YueBoard schema floor must be a positive integer",
            self.native_validator,
        )
        self.assertIn(
            'for source_dir in (root / "cmd", root / "internal")',
            self.native_validator,
        )
        self.assertNotIn(
            'for path in root.rglob("*.go")',
            self.native_validator,
        )

    def test_native_node_contract_is_central_and_blocks_all_product_repositories(
        self,
    ) -> None:
        self.assertEqual(self.native_contract["version"], 9)
        # The retired yueboard_contract_pin is removed. schema_floor is a monotonic minimum (candidate >= contract).
        self.assertIsInstance(self.native_contract["schema_floor"], int)
        self.assertGreaterEqual(self.native_contract["schema_floor"], 183)
        self.assertNotIn("yueboard_contract_pin", self.native_contract)
        self.assertNotIn("deprecated_fields", self.native_contract)
        self.assertEqual(
            self.native_contract["presence"],
            {
                "required_capabilities": [
                    "presence_v2",
                ],
                "release_a_rollout_capabilities": [
                    "credential_limit_v1",
                    "presence_v2",
                ],
                "report_rpc": "/yuenode.v1.NodeControlPlane/ReportDevices",
                "rollout_proof_endpoint": "/api/v1/internal/yueops/nodes/rollout",
                "process_lease_seconds": 240,
                "rollout_order": [
                    "yueboard_control_plane_locked",
                    "yue_node_fleet",
                    "credential_consumers",
                ],
            },
        )
        self.assertEqual(
            self.native_contract["layout"],
            {
                "node-1": {
                    "inventory_type": "hy2",
                    "kernel": "hysteria",
                    "artifact": "/usr/local/bin/yue-node-hy2",
                },
                "node-2": {
                    "inventory_type": "reality",
                    "kernel": "xray",
                    "artifact": "/usr/local/bin/yue-node-vless",
                },
            },
        )

        self.assertEqual(
            self.native_contract["device_identity"],
            {
                "count_basis": "client_declared_hwid_or_network_projection",
                "count_equation": "max_online_identities_and_network_lines",
                "legacy_shared_online_max": 1,
                "diagnostic_only": [
                    "ip",
                    "connection",
                    "protocol",
                    "node",
                    "user_agent",
                ],
                "devices_endpoint": "/api/v1/user/devices",
                "overview_endpoint": "/api/v1/user/overview",
                "reset_endpoint": "/api/v1/user/devices/reset-all",
                "reset_identity_field": "applied_user_ids",
                "account_subscription_api": "/api/v1/user/getSubscribe",
                "account_subscription_prefix": "/s/",
                "third_party_import": "account_subscription",
                "portal_installation_authority": "retired",
                "synthetic_install_identity": "retired",
                "presence_sources": ["memory", "database_projection"],
            },
        )
        self.assertIn(
            "Checkout immutable central native-node policy",
            self.workflow,
        )
        self.assertIn("ref: ${{ github.sha }}", self.workflow)
        self.assertIn(
            "Validate native-node cross-repository contract",
            self.workflow,
        )
        self.assertIn('--kind "$VALIDATION_KIND"', self.workflow)
        self.assertIn("BUILD_PROFILE=auto", self.workflow)
        for kind in ("yue-node", "yueops", "yueboard", "yuelink"):
            self.assertIn(f'"{kind}"', self.native_validator)
        for rpc in (
            "/yuenode.v1.NodeControlPlane/GetConfig",
            "/yuenode.v1.NodeControlPlane/ReportMachineStatus",
        ):
            self.assertIn(rpc, json.dumps(self.native_contract))
        for rpc in (
            "/yuenode.v1.NodeControlPlane/Report",
            "/yuenode.v1.NodeControlPlane/ListMachineNodes",
        ):
            self.assertIn(rpc, self.native_contract["control"]["retired_rpcs"])
        self.assertIn("validate_yueboard", self.native_validator)

    def test_floor57_portal_installation_retirement_is_pinned_fail_closed(self) -> None:
        for required in (
            "internal/modules/subscribe/install_beacon_inject.go",
            "internal/modules/subscribe/presence_beacon.go",
            "00056_drop_portal_handoff_enrollment_receipts.sql",
            "00057_drop_retired_device_subscription_authorities.sql",
            "current_setting('yueboard.retirement_nonce', true), 57, false",
            "current_setting('yueboard.retirement_nonce', true), 57, true",
            '"/d/{authority}"',
            "RecordInstallBeacon",
            "MintInstallToken",
            "install_token",
            "TestRuntimeHasNoSyntheticInstallOrPerDeviceAuthoritySurface",
            "web/src/lib/subscription-client.ts",
            "the portal does not recommend clients without a proven managed profile",
            '"shadowrocket"',
            '"小火箭"',
        ):
            with self.subTest(required=required):
                self.assertIn(required, self.native_validator)

        self.assertNotIn("web/src/lib/device-subscription.ts", self.native_validator)
        self.assertIn("forbid_paths(", self.native_validator)
        self.assertIn("forbid_casefold(", self.native_validator)
        self.assertIn('root / "internal/modules"', self.native_validator)
        self.assertIn('root / "web/src"', self.native_validator)

    def test_retired_path_and_client_name_guards_reject_regressions(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "native_node_contract_validator", NATIVE_VALIDATOR
        )
        self.assertIsNotNone(spec)
        assert spec is not None and spec.loader is not None
        validator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(validator)

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            retired = root / "internal/modules/subscribe/install_beacon_inject.go"
            retired.parent.mkdir(parents=True)
            retired.write_text("package subscribe\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "retired contract paths"):
                validator.forbid_paths(
                    root,
                    ["internal/modules/subscribe/install_beacon_inject.go"],
                    "test Portal runtime",
                )

        for spelling in ("Shadowrocket", "SHADOWROCKET", "小火箭"):
            with self.subTest(spelling=spelling):
                with self.assertRaisesRegex(RuntimeError, "retired contract fragments"):
                    validator.forbid_casefold(
                        f"recommend {spelling}",
                        ["shadowrocket", "小火箭"],
                        "test client catalogue",
                    )

        catalogue = 'export const SUBSCRIPTION_CLIENTS: readonly SubscriptionClient[] = [{id: "clash"}] as const;'
        validator.validate_managed_subscription_catalogue(
            catalogue + '\nexport function shadowrocketSubscriptionURL() {}'
        )
        for spelling in ("Shadowrocket", "SHADOWROCKET", "小火箭", "surfboard"):
            with self.subTest(managed_client=spelling):
                with self.assertRaisesRegex(RuntimeError, "unsupported managed client catalogue"):
                    validator.validate_managed_subscription_catalogue(catalogue.replace('"clash"', repr(spelling)))
        for missing in ("", 'export const SUBSCRIPTION_CLIENTS = [] as const;', catalogue + catalogue):
            with self.subTest(missing_catalogue=missing):
                with self.assertRaisesRegex(RuntimeError, "missing or ambiguous"):
                    validator.validate_managed_subscription_catalogue(missing)

    def test_yue_node_proto_gate_compares_real_canonical_bytes_and_hashes(
        self,
    ) -> None:
        spec = importlib.util.spec_from_file_location(
            "native_node_proto_validator", NATIVE_VALIDATOR
        )
        self.assertIsNotNone(spec)
        assert spec is not None and spec.loader is not None
        validator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(validator)

        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            node = temp / "yue-node"
            yueboard = temp / "yueboard"
            node_proto = node / "proto/yuenode/v1/yuenode.proto"
            canonical_proto = yueboard / "proto/yuenode/v1/yuenode.proto"
            digest = node / "proto/CANONICAL.sha256"
            node_proto.parent.mkdir(parents=True)
            canonical_proto.parent.mkdir(parents=True)

            canonical = b'syntax = "proto3";\n// canonical bytes\n'
            canonical_hash = hashlib.sha256(canonical).hexdigest()
            node_proto.write_bytes(canonical)
            canonical_proto.write_bytes(canonical)
            digest.write_text(
                f"{canonical_hash}  yuenode/v1/yuenode.proto\n",
                encoding="utf-8",
            )
            validator.validate_canonical_proto_mirror(node, yueboard)

            # The producer appends required "# ..." contract comments after
            # the record (yue-node scripts/sync-proto.sh); they are not records.
            digest.write_text(
                f"{canonical_hash}  yuenode/v1/yuenode.proto\n"
                "# publisher: yueboard proto/yuenode/v1/yuenode.proto\n"
                "# package: yuenode.v1\n",
                encoding="utf-8",
            )
            validator.validate_canonical_proto_mirror(node, yueboard)
            # A second record is still refused.
            digest.write_text(
                f"{canonical_hash}  yuenode/v1/yuenode.proto\n"
                f"{canonical_hash}  yuenode/v1/yuenode.proto\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(RuntimeError, "exactly one non-empty"):
                validator.validate_canonical_proto_mirror(node, yueboard)

            # This is the old blind spot: mirror + local digest drift together
            # and remain repository-internally self-consistent. The separately
            # checked-out canonical bytes must still make the central gate red.
            drifted = canonical + b"// independently edited mirror\n"
            node_proto.write_bytes(drifted)
            digest.write_text(
                f"{hashlib.sha256(drifted).hexdigest()}  yuenode/v1/yuenode.proto\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(RuntimeError, "differs byte-for-byte"):
                validator.validate_canonical_proto_mirror(node, yueboard)

            # Equal bytes with a stale/forged pin are independently rejected;
            # a successful gate proves bytes plus all three SHA-256 values.
            node_proto.write_bytes(canonical)
            digest.write_text(
                f"{'0' * 64}  yuenode/v1/yuenode.proto\n", encoding="utf-8"
            )
            with self.assertRaisesRegex(
                RuntimeError, "does not pin the checked-out canonical bytes"
            ):
                validator.validate_canonical_proto_mirror(node, yueboard)

            missing_canonical = subprocess.run(
                [
                    "python3",
                    str(NATIVE_VALIDATOR),
                    "--kind",
                    "yue-node",
                    "--source",
                    str(node),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(missing_canonical.returncode, 1)
            self.assertIn(
                "requires the separately checked-out YueBoard canonical source",
                missing_canonical.stderr,
            )

    def test_transition_advertisement_and_serving_proof_capabilities_are_distinct(
        self,
    ) -> None:
        transition = 'presence["release_a_rollout_capabilities"]'
        serving = 'presence["required_capabilities"]'
        self.assertEqual(self.native_validator.count(transition), 1)
        self.assertGreaterEqual(self.native_validator.count(serving), 1)
        self.assertIn(
            "post process lacks the exact serving capabilities",
            self.native_validator,
        )
        self.assertNotIn(
            "post process lacks the exact credential capabilities",
            self.native_validator,
        )

    def test_retired_yuelink_target_refuses_without_affecting_native_root_validator(self) -> None:
        self.assertNotIn("yuelink", {target["service"] for target in self.validation_targets})
        self.assertNotIn("yuelink", {service["service"] for service in self.services})
        self.assertIn("scripts/plan-build-targets.sh", self.workflow)
        self.assertIn("validation-targets.json", self.target_planner)
        self.assertIn("validation-only targets cannot be promoted as container images", self.workflow)
        self.assertIn("has_builds: ${{ steps.ops_scope.outputs.has_builds || steps.plan.outputs.has_builds }}", self.workflow)
        self.assertIn("if: needs.plan.outputs.has_builds == 'true'", self.workflow)
        self.assertNotIn("matrix.validation == 'yuelink'", self.workflow)
        # The root workspace still invokes this native validator directly.
        self.assertIn("def validate_yuelink(", self.native_validator)
        result = subprocess.run(
            ["bash", str(TARGET_PLANNER), "yuelink", "a" * 40],
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("unknown build service or validation target", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_all_plan_preserves_server_validation_without_retired_client_target(self) -> None:
        result = subprocess.run(
            ["bash", str(TARGET_PLANNER), "all"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        plan = json.loads(result.stdout)
        self.assertTrue(plan["has_builds"])
        self.assertEqual(
            {entry["service"] for entry in plan["matrix"]},
            {
                "yue-node", "yueops-web", "checkin-api", "yue-bot", "yueboard",
            },
        )
        self.assertNotIn("yuelink", {entry["service"] for entry in plan["matrix"]})
        self.assertEqual(
            {entry["validation"] for entry in plan["validation_matrix"]},
            {
                "yue-node", "yueops", "yueboard",
            },
        )
        self.assertEqual(len([entry for entry in plan["validation_matrix"]
                              if entry["validation"] == "yueboard"]), 7)
        node_entries = [entry for entry in plan["validation_matrix"]
                        if entry["validation"] == "yue-node"]
        self.assertEqual(len(node_entries), 2)
        self.assertEqual({entry["node_profile"] for entry in node_entries}, {"hy2", "vless"})

    def test_node_source_only_target_keeps_both_profiles_without_an_image(self) -> None:
        exact_ref = "b" * 40
        result = subprocess.run(
            ["bash", str(TARGET_PLANNER), "yue-node-validation", exact_ref],
            cwd=ROOT, check=True, capture_output=True, text=True,
        )
        plan = json.loads(result.stdout)
        self.assertEqual(plan["matrix"], [])
        self.assertFalse(plan["has_builds"])
        self.assertEqual(
            plan["validation_matrix"],
            [{"repo": "onesyue/yue-node", "ref": exact_ref,
              "validation": "yue-node", "node_profile": profile}
             for profile in ("hy2", "vless")],
        )
        self.assertNotIn("yue-node-validation", {entry["service"] for entry in self.services})
        self.assertIn("-f service=yue-node-validation -f ref=<40-hex-yue-node-sha>", self.readme)

    def test_removed_node_validation_registration_refuses_selection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            planner = root / "scripts" / TARGET_PLANNER.name
            shutil.copyfile(TARGET_PLANNER, planner)
            shutil.copyfile(SERVICES, root / SERVICES.name)
            (root / VALIDATION_TARGETS.name).write_text(json.dumps(
                [target for target in self.validation_targets
                 if target["service"] != "yue-node-validation"]
            ))
            result = subprocess.run(
                ["bash", str(planner), "yue-node-validation", "b" * 40],
                cwd=root, check=False, capture_output=True, text=True,
            )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("unknown build service or validation target", result.stderr)

    def test_node_profiles_both_gate_the_single_release_image(self) -> None:
        result = subprocess.run(
            ["bash", str(TARGET_PLANNER), "yue-node", "a" * 40],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        plan = json.loads(result.stdout)
        self.assertEqual(len(plan["matrix"]), 1)
        self.assertEqual(
            {entry["node_profile"] for entry in plan["validation_matrix"]},
            {"hy2", "vless"},
        )
        self.assertEqual(
            {entry["ref"] for entry in plan["validation_matrix"]},
            {"a" * 40},
        )
        node_step = self.workflow[
            self.workflow.index("- name: Validate yue-node") :
            self.workflow.index("- name: Validate YueBoard backend quality gates")
        ]
        self.assertIn('bash .ci-policy/scripts/node-validation.sh "$NODE_PROFILE" "$GITHUB_WORKSPACE"', node_step)
        node_step = (ROOT / "scripts/node-validation.sh").read_text()
        self.assertIn("go test -race -count=1 -timeout 30m", node_step)
        self.assertIn("./internal/kernel/hysteria/compatobfs/", node_step)
        self.assertIn("-run 'Splice|VendoredVisionReality' ./internal/kernel/xray/", node_step)
        self.assertIn("make build", node_step)

    def test_target_planner_fails_closed_for_unknown_target(self) -> None:
        result = subprocess.run(
            ["bash", str(TARGET_PLANNER), "not-a-product"],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("unknown build service or validation target", result.stderr)

    def test_validation_only_registry_is_closed(self) -> None:
        expected_keys = {"service", "group", "repo", "ref", "validation"}
        names = set()
        source_only = [
            target for target in self.validation_targets
            if not str(target["service"]).startswith("ui-")
        ]
        for target in source_only:
            self.assertEqual(set(target), expected_keys)
            self.assertRegex(target["repo"], r"^onesyue/[A-Za-z0-9._-]+$")
            self.assertEqual(target["ref"], "master")
            self.assertNotIn(target["service"], names)
            names.add(target["service"])
        self.assertEqual(names, {"yue-node-validation"})
        self.assertEqual(
            [target for target in self.validation_targets
             if target["service"] == "yue-node-validation"],
            [{"service": "yue-node-validation", "group": "yue-node-validation",
              "repo": "onesyue/yue-node", "ref": "master", "validation": "yue-node"}],
        )

    def test_native_validator_rejects_invalid_admitted_yueboard_floor(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            yueops = temp / "yueops"
            yueboard = temp / "yueboard"
            yueops.mkdir()
            yueboard.mkdir()
            (yueboard / "schema-floor.txt").write_text("not-a-generation\n", encoding="utf-8")
            result = subprocess.run(
                [
                    "python3",
                    str(NATIVE_VALIDATOR),
                    "--kind",
                    "yueops",
                    "--source",
                    str(yueops),
                    "--yueboard-contract-source",
                    str(yueboard),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "admitted YueBoard schema floor must be a positive integer",
            result.stderr,
        )

    def test_service_matrix_is_closed_and_complete(self) -> None:
        expected_keys = {
            "service",
            "group",
            "repo",
            "ref",
            "validation",
            "context",
            "dockerfile",
            "platforms",
        }
        names = set()
        for service in self.services:
            self.assertEqual(set(service), expected_keys)
            self.assertRegex(service["repo"], r"^onesyue/[A-Za-z0-9._-]+$")
            self.assertEqual(service["ref"], "master")
            self.assertNotIn(service["service"], names)
            names.add(service["service"])
        self.assertEqual(
            names,
            {
                "yue-node", "yueops-web", "checkin-api", "yue-bot", "yueboard",
            },
        )

    def test_promotion_leaves_signed_ledger_delivery_to_ship(self) -> None:
        self.assertRegex(self.workflow, r"(?m)^permissions:\n  contents: read\n")
        promote_start = self.workflow.index(
            "- name: Authorize and promote verified default-branch digest"
        )
        promote_step = self.workflow[promote_start:]
        for anchor in (
            "DIGEST: ${{ steps.build.outputs.digest }}",
            "SOURCE_SHA: ${{ steps.meta.outputs.source_sha }}",
            "IMAGE: ${{ steps.meta.outputs.image }}",
        ):
            with self.subTest(anchor=anchor):
                self.assertIn(anchor, promote_step)
        code = "\n".join(
            line for line in self.workflow.splitlines() if not line.lstrip().startswith("#")
        )
        for forbidden in (
            r"\bgit\s+push\b",
            r"\bgit\s+commit\b",
            r"repos/onesyue/yueto/(?:contents|git)",
            r"release\.yaml",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotRegex(code, forbidden)
        for line in code.splitlines():
            self.assertNotIn(line.strip(), {
                "contents: write",
                "contents: 'write'",
                'contents: "write"',
            })
        self.assertNotIn("permission-contents: write", code)
        self.assertNotIn("permission-pull-requests: write", code)
        self.assertNotIn("create-github-app-token", code)
        self.assertNotIn("open_release_pr", code)
        self.assertNotIn("\n  release-pr:\n", code)
        self.assertNotRegex(code, r"\bgh\s+pr\s+(?:create|merge|close)\b")
        self.assertIn("release.yaml", self.readme)
        self.assertIn("scripts/ship.sh", self.readme)


if __name__ == "__main__":
    unittest.main()
