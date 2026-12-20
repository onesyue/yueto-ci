"""Offline contract diagnostics, discoverable by both pytest and policy CI."""

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_ytc_trust_contract_20261210 import CONTRACT, KEYS, _write, yuelink_files
from test_yuelink_native_contract import _seed_yuelink_fixture

from scripts.native_node_contract import fragments, trust

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
REPORT = SCRIPTS / "native_node_contract/test_contract_report.py"
ROOTS = "lib/shared/trust_roots.dart"


class NativeNodeContractDiagnostics(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def report(self, kind, code, *extra):
        result = subprocess.run(
            [
                sys.executable,
                str(REPORT),
                "--kind",
                kind,
                "--source",
                str(self.root),
                *extra,
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertEqual(report["exit_code"], code)
        return report

    def test_multiple_components_keep_the_first_cli_error(self):
        _seed_yuelink_fixture(self.root)
        _write(self.root, yuelink_files())
        self.assertEqual(self.report("yuelink", 0)["mismatches"], {})
        summary = self.root / "lib/domain/account/device_summary.dart"
        summary.write_text(
            summary.read_text(encoding="utf-8").replace(
                "shared_online presence_source", ""
            ),
            encoding="utf-8",
        )
        (self.root / ROOTS).unlink()
        report = self.report("yuelink", 1)
        self.assertEqual(
            report["checks"],
            {"proto": "not_run", "fragments": "failed", "trust": "failed"},
        )
        failures = report["mismatches"]
        self.assertEqual(
            failures["fragments"]["source"], "YueLink strict device identity projection"
        )
        self.assertEqual(failures["fragments"]["reason"], "missing")
        self.assertEqual(
            failures["fragments"]["fragments"], ["shared_online", "presence_source"]
        )
        self.assertIn(ROOTS, failures["trust"]["message"])
        self.assertEqual(
            report["message"],
            "native node contract failed: " + failures["fragments"]["message"],
        )

    def test_retired_fragment_does_not_hide_passing_trust(self):
        _seed_yuelink_fixture(self.root)
        _write(self.root, yuelink_files())
        retired = "onlineDevices + (sharedOnline ? 1 : 0)"
        with (self.root / "lib/domain/account/device_summary.dart").open(
            "a", encoding="utf-8"
        ) as file:
            file.write(retired)
        report = self.report("yuelink", 1)
        self.assertEqual(report["checks"]["trust"], "passed")
        self.assertEqual(set(report["mismatches"]), {"fragments"})
        self.assertEqual(report["mismatches"]["fragments"]["reason"], "retired")
        self.assertEqual(report["mismatches"]["fragments"]["fragments"], [retired])

    def test_missing_checkouts_identify_each_failed_component(self):
        for kind in ("yueboard", "yueops", "yue-node"):
            with self.subTest(kind=kind):
                report = self.report(
                    kind, 1, "--yueboard-contract-source", str(self.root)
                )
                failed = {"fragments", "trust"}
                if kind == "yue-node":
                    failed.add("proto")
                self.assertEqual(set(report["mismatches"]), failed)
                for item in report["mismatches"].values():
                    self.assertIn("unavailable", item["message"])

    def test_get_and_post_drift_identifies_the_subscription_verb(self):
        _write(self.root, yuelink_files())
        url = CONTRACT["device_identity"]["account_subscription_api"]
        for call, reason, expected in (
            ("", "missing", f"getRawData({url!r})"),
            (
                f"getRawData({url!r}); postRawData({url!r})",
                "retired",
                f"post*({url!r})",
            ),
        ):
            with self.subTest(reason=reason):
                _seed_yuelink_fixture(self.root, subscribe_call=call)
                failure = self.report("yuelink", 1)["mismatches"]["fragments"]
                self.assertEqual(failure["reason"], reason)
                self.assertEqual(failure["fragments"], [expected])

    def test_corrupt_file_names_the_path_for_each_reader(self):
        path = self.root / "bad.go"
        path.write_bytes(b"\xff")
        error = r"UTF-8.*bad\.go"
        with self.assertRaisesRegex(RuntimeError, error):
            fragments.read(path)
        with self.assertRaisesRegex(RuntimeError, error):
            fragments.read_package(self.root, "*.go", min_files=1)
        with self.assertRaisesRegex(RuntimeError, error):
            fragments.read_tree(self.root, ("*.go",), min_files=1)

    def test_fragment_guards_reject_broken_declarations(self):
        broken = json.loads('[null, "one", {}, [], [null], [42], [""], ["ok", " "]]')
        for guard in (fragments.require, fragments.forbid, fragments.forbid_casefold):
            for invalid in broken:
                with (
                    self.subTest(guard=guard.__name__, invalid=invalid),
                    self.assertRaisesRegex(RuntimeError, "fixture.*fragment"),
                ):
                    guard("ok", invalid, "fixture")

    def test_malformed_trust_policy_fails_before_source_reads(self):
        for section, name, value, expected in (
            ("keys", "roster", None, "base64"),
            ("keys", "roster", "AAAA", "32-byte"),
            ("planes", "roster", [[]], "unknown key"),
            ("documents", "client-config", None, "must be an object"),
            ("documents", "client-config", {"plane": []}, "unknown plane"),
        ):
            with self.subTest(section=section, name=name, value=value):
                policy = copy.deepcopy(CONTRACT)
                policy["trust_plane"][section][name] = value
                with self.assertRaisesRegex(RuntimeError, "YTC: .*" + expected):
                    trust.validate_trust("yuelink", self.root, policy)
        for name in ("client-config", "update-manifest", "edge-roster"):
            with self.subTest(missing=name):
                policy = copy.deepcopy(CONTRACT)
                del policy["trust_plane"]["documents"][name]
                with self.assertRaisesRegex(RuntimeError, "YTC: .*" + name):
                    trust.validate_trust("yuelink", self.root, policy)

    def test_update_map_accepts_explicit_const_and_comments(self):
        files = yuelink_files()
        files[ROOTS] = files[ROOTS].replace(
            "= <String, String>{", "= const <String, String>{ // active keys"
        )
        trust.validate_trust("yuelink", _write(self.root, files), CONTRACT)

    def test_update_map_binds_each_id_to_its_own_key(self):
        files = yuelink_files()
        roots = files[ROOTS]
        current = KEYS["update-manifest-2026-01"]
        upcoming = KEYS["update-manifest-2026-09"]
        entry = f"kUpdateManifestNextKeyId: '{upcoming}',"
        mutations = {
            "missing": roots.replace(entry, ""),
            "commented": roots.replace(entry, "// " + entry),
            "duplicate": roots.replace(entry, entry + "\n  " + entry),
            "malformed": roots.replace(upcoming, "broken!"),
            "wrong plane": roots.replace(upcoming, KEYS["roster"]),
            "swapped": roots.replace(current, "TEMP")
            .replace(upcoming, current)
            .replace("TEMP", upcoming),
            "unrelated map": roots.replace("kUpdateManifestPublicKeysB64", "otherMap"),
        }
        for name, mutation in mutations.items():
            with self.subTest(mutation=name):
                files[ROOTS] = mutation
                _write(self.root, files)
                with self.assertRaisesRegex(RuntimeError, "YTC: YueLink"):
                    trust.validate_trust("yuelink", self.root, CONTRACT)
