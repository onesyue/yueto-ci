"""Synthetic fixtures for the read-only policy and deadman validator."""

import base64
import contextlib
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from policy import validate_contracts as validator

FLAGS = Path("policy/flags.json")
CLASSES = Path("policy/literal-classes.json")
WEEKLY = Path("policy/weekly-vuln-scan-targets.json")
SIGNERS = Path("policy/yueops-owner-signers.json")
RING = Path("policy/yueops-owner.gpg")
PIN = validator.MIRROR / "yueops-producer.json"
OBSERVER = validator.MIRROR / validator.CONTRACT
CHECKER = validator.MIRROR / validator.CHECKER
PRIMARY = "A" * 40
SIGNER = "B" * 40


def digest(data):
    return hashlib.sha256(data).hexdigest()


def listing(kind, fingerprint, capabilities="s", validity="-"):
    return f"{kind}:{validity}::::::::::{capabilities}:\nfpr:::::::::{fingerprint}:\n".encode()


def synthetic_host_key():
    blob = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes(range(32))
    return {
        "algorithm": "ssh-ed25519",
        "public_key": base64.b64encode(blob).decode(),
        "sha256_fingerprint": "SHA256:"
        + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("="),
    }


class ContractTest(unittest.TestCase):
    def write(self, relative, data):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())

    def read(self, relative):
        return json.loads((self.root / relative).read_bytes())

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.write(RING, b"fixture")
        self.write(
            SIGNERS,
            {
                "schema": 1,
                "primary": PRIMARY,
                "signer": SIGNER,
                "keyring_sha256": digest(b"fixture"),
            },
        )
        gpg = patch.object(validator.subprocess, "run")
        self.gpg = gpg.start()
        self.addCleanup(gpg.stop)
        self.gpg.return_value = subprocess.CompletedProcess(
            [], 0, listing("pub", PRIMARY) + listing("sub", SIGNER), b"hidden"
        )

        kinds = [
            "govulncheck",
            "pip-audit",
            "npm-audit",
            "pnpm-audit",
            "dart-outdated",
            "syft",
        ]
        self.write(
            WEEKLY,
            {
                "schema_version": 1,
                "report_only": True,
                "minimum_repositories": 7,
                "minimum_scanner_runs": 10,
                "required_kinds": kinds,
                "repositories": [
                    {"name": f"demo-{index}", "private": False, "scanners": [kind]}
                    for index, kind in enumerate(kinds + ["syft"])
                ],
            },
        )
        self.write("scripts/sample.py", b"# fixture\n")
        self.write(
            CLASSES,
            {
                "schema": 1,
                "area": "scripts",
                "classes": ["tunable", "host-path", "domain", "port"],
                "files": {"scripts/sample.py": {"port": 0}},
            },
        )
        self.write(
            FLAGS,
            {
                "flags": [
                    {
                        "name": "SAMPLE",
                        "default": "1",
                        "kind": "switch",
                        "workflows": ["build.yml"],
                    },
                    {
                        "name": "SAMPLE",
                        "default": "0",
                        "kind": "switch",
                        "workflows": ["probe.yml"],
                    },
                ]
            },
        )
        self.write(".github/workflows/build.yml", b"env:\n  SAMPLE: '1'\n")
        self.write(".github/workflows/probe.yml", b"env:\n  SAMPLE: '0'\n")

        host = synthetic_host_key()
        receipt = "/var/lib/yue-alert-heartbeat/heartbeat.json"
        self.write(CHECKER, b"# fixture checker\n")
        self.write(
            OBSERVER,
            {
                "schema_version": 1,
                "canonical": {
                    "repository": "onesyue/yueops",
                    "emitter_path": "scripts/alert-chain-heartbeat.sh",
                    "checker_path": validator.CHECKER,
                    "checker_sha256": digest(b"# fixture checker\n"),
                },
                "receiver": {
                    "repository": "onesyue/yueto-ci",
                    "workflow_path": validator.WORKFLOW,
                    "schedule_cron": "17,47 * * * *",
                    "max_age_seconds": 2700,
                    "manual_missing_drill_input": "drill_missing",
                    "schedule_liveness_audit_days": 45,
                    "local_manual_fallback_workflow": "retired",
                },
                "transport": {
                    "host_role": "panel_host_public",
                    "port": 22,
                    "user": "deadman-reader",
                    "receipt_path": receipt,
                    "secret_name": "DEADMAN_SSH_KEY_B64",
                    "authorized_keys_forced_command": "/usr/bin/cat -- " + receipt,
                    "host_key": host,
                },
            },
        )
        self.write(
            validator.WORKFLOW,
            rf"""on:
  schedule:
    - cron: '17,47 * * * *'
  workflow_dispatch:
    inputs:
      drill_missing:
        type: boolean
        default: false
jobs:
  deadman:
    steps:
      - name: Fetch heartbeat receipt from panel_host_public
        env:
          DEADMAN_USER: 'deadman-reader'
          SSH_KEY_B64: ${{{{ secrets.DEADMAN_SSH_KEY_B64 }}}}
        run: |
          printf '%s %s %s\n' "${{PANEL_HOST}}" 'ssh-ed25519' \
            '{host["public_key"]}' > ~/.ssh/known_hosts_deadman
          timeout 75s ssh -o StrictHostKeyChecking=yes \
            -o UserKnownHostsFile=~/.ssh/known_hosts_deadman \
            "${{DEADMAN_USER}}@${{PANEL_HOST}}" '/usr/bin/cat -- {receipt}' \
            > receipt.json 2> ssh.err || {{
            exit 1
          }}
      - name: Decide using the canonical YueOps policy
        run: >-
          python3 .ci-receiver/deadman/canonical/{validator.CHECKER}
          --receipt receipt.json
          --max-age-seconds 2700
""".encode(),
        )
        self.repin()

    def repin(self):
        self.write(
            PIN,
            {
                "repository": "onesyue/yueops",
                "sha": "c" * 40,
                "copies": [
                    {
                        "source": name,
                        "copy": name,
                        "sha256": digest(
                            (self.root / validator.MIRROR / name).read_bytes()
                        ),
                    }
                    for name in (validator.CHECKER, validator.CONTRACT)
                ],
            },
        )

    def assert_violation(self, relative, reason):
        errors = validator.check(self.root)
        self.assertTrue(
            any(
                error.startswith(str(relative)) and reason in error for error in errors
            ),
            errors,
        )
        self.assertNotIn("hidden", str(errors))

    def rejected_edits(self, relative, edits):
        original = (self.root / relative).read_bytes()
        for path, value, reason in edits:
            with self.subTest(path=path, reason=reason):
                data = json.loads(original)
                parent = data
                for key in path[:-1]:
                    parent = parent[key]
                parent[path[-1]] = value
                self.write(relative, data)
                if relative == OBSERVER:
                    self.repin()
                self.assert_violation(relative, reason)
        self.write(relative, original)
        if relative == OBSERVER:
            self.repin()

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = validator.main(list(args))
        return status, out.getvalue(), err.getvalue()

    def test_valid_tree_is_read_only_and_gpg_is_isolated(self):
        def snapshot():
            return {
                p: (p.stat().st_mtime_ns, p.read_bytes())
                for p in self.root.rglob("*")
                if p.is_file()
            }

        before = snapshot()
        code, out, err = self.invoke("--root", str(self.root))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("校验通过", out)
        self.assertEqual(before, snapshot())
        self.gpg.assert_called_once()
        command = self.gpg.call_args.args[0]
        for flag in (
            "--no-options",
            "--no-keyring",
            "--no-autostart",
            "--show-keys",
            "--homedir",
        ):
            self.assertIn(flag, command)
        self.assertFalse(Path(command[command.index("--homedir") + 1]).exists())
        self.assertEqual(self.gpg.call_args.kwargs["input"], b"fixture")

    def test_cli_reports_independent_errors_without_echoing_untrusted_values(self):
        self.write(FLAGS, b'{"flags": [], "hidden": true}')
        self.write(WEEKLY, b'{"hidden": ')
        self.write(SIGNERS, b'{"schema": 1}')
        code, out, err = self.invoke("--root", str(self.root))
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(len(err.splitlines()), 3)
        for reason in (
            str(FLAGS),
            "未知字段",
            str(WEEKLY),
            "第 1 行",
            str(SIGNERS),
            "signer 缺失",
        ):
            self.assertIn(reason, err)
        self.assertNotIn("hidden", err)
        self.assertEqual(self.invoke("--unknown")[0], 2)
        self.assertEqual(self.invoke("--help")[0], 0)

    def test_malformed_bytes_duplicates_and_wrong_root_type(self):
        for raw, reason in (
            (b"\xff", "UTF-8"),
            (b"[", "JSON"),
            (b"null", "对象"),
            (b'{"flags": [NaN]}', "非有限数字"),
            (b'{"flags": [], "fl\\u0061gs": []}', "重复字段"),
            (b'{"flags":[{"name":"hidden", "name":"SAMPLE"}]}', "重复字段"),
        ):
            with self.subTest(reason=reason):
                self.write(FLAGS, raw)
                self.assert_violation(FLAGS, reason)
        with (
            patch.object(validator.json, "loads", side_effect=RecursionError),
            self.assertRaisesRegex(validator.Violation, "嵌套"),
        ):
            validator.document(self.root / FLAGS)

    def test_symlinked_files_and_parent_directories_are_rejected(self):
        for relative, contract in (
            (RING, SIGNERS),
            (PIN, PIN),
            (CHECKER.parent, OBSERVER),
            (Path(".github/workflows/build.yml"), FLAGS),
        ):
            with self.subTest(path=relative):
                path = self.root / relative
                moved = path.rename(path.with_suffix(".saved"))
                path.symlink_to(moved)
                self.assert_violation(contract, "符号链接")
                path.unlink()
                moved.rename(path)

    def test_flag_sources_cannot_collide_or_disappear(self):
        first = self.read(FLAGS)["flags"][0]
        self.rejected_edits(
            FLAGS,
            [
                (("flags",), [], "非空数组"),
                (("flags", 0), {"name": "SAMPLE"}, "kind 缺失"),
                (("flags", 0, "hidden"), True, "未知字段"),
                (("flags", 0, "kind"), [], "kind"),
                (("flags", 0, "default"), False, "default"),
                (("flags", 0, "workflows"), "build.yml", "非空数组"),
                (("flags", 0, "workflows"), ["../build.yml"], "格式错误"),
                (("flags", 0, "workflows"), ["other.yml"], "来源"),
                (("flags", 1), first, "重复绑定"),
                (
                    ("flags",),
                    [
                        dict(first, input="enable"),
                        dict(first, input="enable", name="OTHER"),
                    ],
                    "重复绑定",
                ),
                (("flags", 0, "default"), "0", "默认值不符"),
            ],
        )
        self.write(".github/workflows/new.yml", b"env:\n  HIDDEN: 'true'\n")
        self.assert_violation(FLAGS, "未登记")

    def test_scanner_coverage_and_strict_types(self):
        original = self.read(WEEKLY)
        self.rejected_edits(
            WEEKLY,
            [
                (("schema_version",), True, "schema_version"),
                (("report_only",), 1, "report_only"),
                (("minimum_repositories",), 6, "minimum_repositories"),
                (("minimum_scanner_runs",), 9, "minimum_scanner_runs"),
                (("minimum_scanner_runs",), 10.0, "minimum_scanner_runs"),
                (("required_kinds",), ["syft"], "未覆盖"),
                (("required_kinds", 0), "syft", "重复扫描器"),
                (("repositories",), original["repositories"][:-1], "下限"),
                (("repositories", 0, "name"), "demo-1", "仓库重复"),
                (("repositories", 0, "private"), 0, "布尔值"),
                (("repositories", 0, "hidden"), 1, "未知字段"),
                (("repositories", 0, "scanners"), ["syft", "syft"], "重复扫描器"),
                (("repositories", 0, "scanners"), ["syft"], "未分配"),
                (("repositories", 0, "scanners"), [[]], "未知扫描器"),
            ],
        )

    def test_literal_counts_are_typed_and_belong_to_real_scripts(self):
        self.rejected_edits(
            CLASSES,
            [
                (("classes", 0), "port", "classes"),
                (("files",), {"scripts/gone.py": {}}, "files[0]"),
                (("files",), {"scripts/../gone.py": {}}, "格式错误"),
                (("files",), {"scripts/sample.py": {"hidden": 1}}, "未知字段"),
                (("files", "scripts/sample.py", "port"), True, "非负整数"),
                (("files", "scripts/sample.py", "port"), -1, "非负整数"),
            ],
        )
        self.write(CLASSES, dict(self.read(CLASSES), files={}))
        self.assertEqual(validator.check(self.root), [])

    def test_signer_identity_and_keyring_digest_are_independent(self):
        self.rejected_edits(
            SIGNERS,
            [
                (("schema",), True, "schema"),
                (("signer",), SIGNER.lower(), "格式错误"),
                (("primary",), SIGNER, "不应"),
                (("primary",), "C" * 40, "primary"),
                (("signer",), "D" * 40, "signer"),
                (("keyring_sha256",), "a" * 63, "格式错误"),
            ],
        )
        self.gpg.reset_mock()
        self.write(RING, b"changed")
        self.assert_violation(SIGNERS, "keyring_sha256")
        self.gpg.assert_not_called()

    def test_gpg_must_bind_a_usable_signing_subkey_under_one_primary(self):
        pub = listing("pub", PRIMARY)
        sub = listing("sub", SIGNER)
        for output in (
            b"",
            b"pub:",
            b"fpr:",
            pub,
            sub + pub,
            sub + pub + sub,
            pub + sub + pub,
            pub + sub + sub,
            pub + listing("sub", SIGNER, "e"),
            pub + listing("sub", SIGNER, validity="r"),
            listing("pub", PRIMARY, validity="e") + sub,
            pub + listing("ssb", SIGNER),
        ):
            with self.subTest(length=len(output)):
                self.gpg.return_value.stdout = output
                self.assert_violation(SIGNERS, str(SIGNERS))
        self.gpg.return_value = subprocess.CompletedProcess([], 1, pub + sub, b"hidden")
        self.assert_violation(SIGNERS, "GnuPG")
        for error in (
            FileNotFoundError("hidden"),
            subprocess.TimeoutExpired("hidden", 1),
        ):
            self.gpg.side_effect = error
            self.assert_violation(SIGNERS, "GnuPG")

    def test_producer_and_validator_reject_duplicate_keys_before_last_value_wins(self):
        original = (self.root / PIN).read_bytes()
        for name in (b"sha", b"sha256"):
            with self.subTest(field=name):
                field = b'"' + name + b'":'
                self.write(
                    PIN, original.replace(field, field + b'"hidden", ' + field, 1)
                )
                with self.assertRaisesRegex(SystemExit, "not the yueops contract"):
                    validator.producer.load_pin(self.root / validator.MIRROR)
                self.assert_violation(PIN, "重复字段")

    def test_producer_rejects_ambiguous_copies_and_invalid_commit_ids(self):
        copies = self.read(PIN)["copies"]
        self.rejected_edits(
            PIN,
            [
                (("sha",), "F" * 40, "sha"),
                (("sha",), "0" * 40, "sha"),
                (("copies",), copies[:1], "数量"),
                (("copies",), copies[::-1], "source"),
                (("copies", 1), copies[0], "source"),
                (("copies", 0, "copy"), "../hidden", "copy"),
                (("copies", 1, "hidden"), True, "未知字段"),
                (("copies", 1, "sha256"), "d" * 64, "sha256"),
            ],
        )

    def test_repinning_the_checker_cannot_hide_stale_observer_digest(self):
        self.write(CHECKER, b"# changed checker\n")
        self.assert_violation(PIN, "copies[0].sha256")
        self.repin()
        self.assert_violation(OBSERVER, "canonical.checker_sha256")
        self.assertEqual(len(validator.check(self.root)), 1)

    def test_repinning_an_invalid_observer_is_insufficient(self):
        self.rejected_edits(
            OBSERVER,
            [
                (("schema_version",), True, "schema_version"),
                (("canonical", "checker_path"), "../hidden", "checker_path"),
                (("receiver", "max_age_seconds"), 2701, "max_age_seconds"),
                (("receiver", "max_age_seconds"), 2700.0, "max_age_seconds"),
                (("receiver", "schedule_cron"), "hidden", "schedule_cron"),
                (
                    ("receiver", "schedule_liveness_audit_days"),
                    0,
                    "schedule_liveness_audit_days",
                ),
                (("transport", "host"), "hidden", "未知字段"),
                (
                    ("transport", "authorized_keys_forced_command"),
                    "hidden",
                    "forced_command",
                ),
                (("transport", "host_key", "public_key"), "!", "格式错误"),
                (("transport", "host_key", "public_key"), "A" * 68, "算法"),
                (
                    ("transport", "host_key", "sha256_fingerprint"),
                    "hidden",
                    "fingerprint",
                ),
            ],
        )

    def test_receiver_checks_active_workflow_values(self):
        workflow = (self.root / validator.WORKFLOW).read_bytes()
        for before, after, reason in (
            (b"2700", b"27000", "max_age_seconds"),
            (b"17,47", b"18,48", "schedule_cron"),
            (b"printf '", b"# printf '", "public_key"),
            (b"/usr/bin/cat", b"/bin/false", "receipt_path"),
            (b"heartbeat.json'", b"heartbeat.json.old'", "receipt_path"),
            (b"StrictHostKeyChecking=yes", b"StrictHostKeyChecking=no", "主机校验"),
            (b"deadman-reader", b"hidden", "DEADMAN_USER"),
            (b"default: false", b"default: true", "default"),
            (b"alert-chain-deadman-check.py", b"other.py", "检查器路径"),
        ):
            with self.subTest(field=reason):
                # A stale command in a different step cannot satisfy the contract.
                stale = b"      - name: Old\n        run: |\n          echo --max-age-seconds 2700\n"
                self.write(validator.WORKFLOW, workflow.replace(before, after) + stale)
                self.assert_violation(OBSERVER, reason)
