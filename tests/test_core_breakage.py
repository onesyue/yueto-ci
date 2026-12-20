"""Carried documents must not reintroduce removed sing-box or Xray keys."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_core_breakage.py"
RUNNER = ROOT / "scripts" / "run-policy-tests.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class CoreBreakageTest(unittest.TestCase):
    def run_checker(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=False,
        )

    def test_json_counts_catalogs_and_skips_without_paths_or_values(self):
        checker = _load(SCRIPT, "check_core_breakage")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            (root / ".git" / "invalid.json").write_text("{")
            (root / "private-marker.txt").write_text("ignored")
            (root / "blank.json").write_text(" \n")
            (root / "empty.yaml").write_text("# private-marker\n")
            config = root / "private-marker.YML"
            config.write_text("null\n---\n{}\n")
            clean = self.run_checker(root)
            self.assertEqual((clean.returncode, clean.stderr), (0, ""))
            self.assertEqual(clean.stdout, f"core breakage ok: documents=1 keys={len(checker.UNAMBIGUOUS)} findings=0\n")
            result = self.run_checker(root, "--json")
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            expected = {
                "status": "accepted", "documents": 1, "violations": {},
                "checked_rules": [checker.CATALOG_114, checker.CATALOG_116, checker.CATALOG_XRAY],
                "skipped_inputs": {"directory": 1, "unsupported": 1, "empty": 2, "null": 1},
            }
            self.assertEqual(json.loads(result.stdout), expected)
            removed = {
                "private-marker/~": [
                    {checker.SINGBOX_114_REMOVED_KEYS[0]: "private-marker"},
                    {checker.SINGBOX_114_REMOVED_KEYS[1]: "private-marker"},
                    {checker.SINGBOX_116_ANNOUNCED_KEYS[0]: "private-marker"},
                    {checker.XRAY_26_REMOVED_KEYS[0]: "private-marker"},
                ],
            }
            config.write_text(config.read_text() + "---\n" + json.dumps(removed))
            result = self.run_checker("--json", root)
            self.assertEqual((result.returncode, result.stderr), (1, ""))
            expected.update(status="rejected", documents=2, violations={
                checker.CATALOG_114: 2, checker.CATALOG_116: 1, checker.CATALOG_XRAY: 1,
            })
            self.assertEqual(json.loads(result.stdout), expected)
            self.assertEqual(self.run_checker(root, "--json").stdout, result.stdout)
            self.assertIn("/private-marker~1~0/0/", self.run_checker(root).stderr)

    def test_missing_root_file_root_and_unreadable_document_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "private-marker"
            file = root / "file"
            file.touch()
            (root / "broken.json").symlink_to(missing)
            for path in (missing, file, root):
                with self.subTest(path=path):
                    result = self.run_checker(path)
                    self.assertEqual((result.returncode, result.stdout), (1, ""))
                    self.assertNotIn("Traceback", result.stderr)
                    result = self.run_checker("--json", path)
                    self.assertEqual((result.returncode, result.stderr), (1, ""))
                    self.assertEqual(json.loads(result.stdout), {
                        "status": "error", "documents": 0, "checked_rules": [],
                        "skipped_inputs": {}, "violations": {"unreadable": 1},
                    })

    def test_invalid_documents_and_arguments_do_not_leak(self):
        for suffix, data, category in (
            ("json", b'{"private-marker":', "invalid_json"),
            ("json", b'{"private-marker":NaN}', "invalid_json"),
            ("yaml", b"private-marker: [", "invalid_yaml"),
            ("yaml", b"private-marker: 2026-02-31", "invalid_yaml"),
            ("yaml", b"flag: !!bool private-marker", "invalid_yaml"),
            ("yaml", b"time: !!timestamp private-marker", "invalid_yaml"),
            ("yaml", b"number: !!int ''", "invalid_yaml"),
            ("yaml", b"&loop [*loop]", "nesting"),
            ("json", b"[" * 2000 + b"]" * 2000, "nesting"),
            ("yml", b"private-marker: \xff", "encoding"),
        ):
            with self.subTest(category=category), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / f"private-marker.{suffix}"
                path.write_bytes(data)
                result = self.run_checker("--json", tmp)
                self.assertEqual((result.returncode, result.stderr), (1, ""))
                self.assertEqual(json.loads(result.stdout)["status"], "error")
                self.assertEqual(json.loads(result.stdout)["violations"], {category: 1})
                self.assertNotIn("private-marker", result.stdout)
        result = self.run_checker("--json", "private-marker", "extra")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["violations"], {"usage": 1})
        self.assertNotIn("private-marker", result.stdout + result.stderr)

    def test_carried_documents_exclude_removed_core_keys(self):
        checker = _load(SCRIPT, "check_core_breakage")
        runner = _load(RUNNER, "run_policy_tests")
        self.assertIn("test_core_breakage", runner.discovered_modules(ROOT / "tests"))
        self.assertIn("R2-05 #483", checker.__doc__ or "")
        self.assertEqual(len(checker.UNAMBIGUOUS), len(set(checker.UNAMBIGUOUS)))

        source = Path(__file__).read_text(encoding="utf-8")
        quoted = []
        for key in checker.UNAMBIGUOUS:
            quoted.append(key)
        quoted.extend(checker.SINGBOX_116_DNS_RULE_KEYS)
        quoted.extend(checker.SINGBOX_116_DNS_ADDRESS_FILTER_KEYS)
        quoted.append(checker.SINGBOX_116_TLS_ACME)
        quoted.append(checker.SINGBOX_114_DNS_SERVER_ADDRESS)
        quoted.append(checker.XRAY_26_REMOVED_SECURITY)
        for key in quoted:
            self.assertNotIn(f'"{key}"', source)
            self.assertNotIn(f"'{key}'", source)

        findings, documents = checker.scan_root(ROOT)
        self.assertGreater(documents, 0)
        self.assertEqual(findings, [])
        clean = subprocess.run(
            [sys.executable, str(SCRIPT), str(ROOT)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertIn("findings=0", clean.stdout)

        address = checker.SINGBOX_114_DNS_SERVER_ADDRESS
        detour = checker.SINGBOX_114_DNS_SERVER_DETOUR
        server_type = checker.SINGBOX_114_DNS_SERVER_TYPE
        strategy = checker.SINGBOX_DNS_STRATEGY
        outbound = checker.SINGBOX_DNS_RULE_OUTBOUND
        acme = checker.SINGBOX_116_TLS_ACME
        tls_parent = checker.SINGBOX_116_TLS_PARENT
        address_filter = checker.SINGBOX_116_DNS_ADDRESS_FILTER_KEYS[0]
        match_response = checker.SINGBOX_116_MATCH_RESPONSE
        network = checker.XRAY_26_NETWORK
        stream = checker.XRAY_26_STREAM_SETTINGS
        removed_transport = checker.XRAY_26_REMOVED_TRANSPORTS[0]
        security = checker.XRAY_26_SECURITY
        removed_security = checker.XRAY_26_REMOVED_SECURITY

        removed = {key: "example.test" for key in checker.UNAMBIGUOUS}
        legacy_server = {
            address: "192.0.2.53",
            strategy: "ipv4_only",
            detour: "direct",
        }
        current_server = {
            server_type: "udp",
            "server": "192.0.2.53",
            detour: "direct",
        }
        inline_acme = {
            "inbounds": [{tls_parent: {acme: {"domain": ["example.com"]}}}],
        }
        provider_acme = {
            "certificate_providers": [{"type": acme}],
        }
        current_route_rule = {"route": {"rules": [{outbound: "direct"}]}}
        current_filter = {
            "dns": {"rules": [{address_filter: ["192.0.2.0/24"], match_response: True}]},
        }
        removed_xray = {
            "outbounds": [
                {stream: {network: removed_transport}},
                {security: removed_security},
            ],
        }
        current_transport = {"outbounds": [{stream: {network: "tcp"}}]}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_root = root / "bad"
            good_root = root / "good"
            bad_root.mkdir()
            good_root.mkdir()
            (bad_root / "removed.json").write_text(
                json.dumps({
                    "inbounds": [removed, inline_acme["inbounds"][0]],
                    "dns": {
                        "servers": [legacy_server],
                        "rules": [{
                            outbound: "direct",
                            strategy: "ipv4_only",
                            address_filter: ["192.0.2.0/24"],
                        }],
                    },
                    "outbounds": removed_xray["outbounds"],
                }),
                encoding="utf-8",
            )
            (good_root / "current.json").write_text(
                json.dumps({
                    "dns": {
                        "servers": [current_server],
                        "rules": current_filter["dns"]["rules"],
                    },
                    "certificate_providers": provider_acme["certificate_providers"],
                    **current_route_rule,
                    "outbounds": current_transport["outbounds"],
                }),
                encoding="utf-8",
            )
            bad, _bad_documents = checker.scan_root(bad_root)
            good, _good_documents = checker.scan_root(good_root)
            cli = subprocess.run(
                [sys.executable, str(SCRIPT), str(bad_root)],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )

        catalogs = {item.catalog for item in bad}
        self.assertEqual(catalogs, {
            checker.CATALOG_114,
            checker.CATALOG_116,
            checker.CATALOG_XRAY,
        })
        keys = {item.key for item in bad}
        self.assertTrue(set(checker.UNAMBIGUOUS).issubset(keys))
        self.assertIn(address, keys)
        self.assertIn(detour, keys)
        self.assertIn(acme, keys)
        self.assertIn(outbound, keys)
        self.assertIn(strategy, keys)
        self.assertIn(address_filter, keys)
        self.assertIn(network, keys)
        self.assertIn(security, keys)
        self.assertEqual(good, [])
        self.assertEqual(cli.returncode, 1, cli.stdout)
        self.assertIn(checker.CATALOG_114, cli.stderr)


if __name__ == "__main__":
    unittest.main()
