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
    def json_scan(self, root, expected_code, *extra):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--json", str(root), *extra],
            capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual((result.returncode, result.stderr), (expected_code, ""), result)
        report = json.loads(result.stdout)
        self.assertEqual(report["ok"], expected_code == 0)
        return report

    def test_json_reports_only_breaking_changes_between_snapshots(self):
        checker = _load(SCRIPT, "check_core_breakage")
        stream, network = checker.XRAY_26_STREAM_SETTINGS, checker.XRAY_26_NETWORK
        security, old = checker.XRAY_26_SECURITY, checker.XRAY_26_REMOVED_SECURITY
        outbound = checker.SINGBOX_DNS_RULE_OUTBOUND
        address_filter = checker.SINGBOX_116_DNS_ADDRESS_FILTER_KEYS[0]
        rule = {address_filter: ["192.0.2.0/24"], checker.SINGBOX_116_MATCH_RESPONSE: True}
        transport = {network: "tcp"}
        config = {
            "metadata": {security: old, network: checker.XRAY_26_REMOVED_TRANSPORTS[0]},
            "route": {"rules": [{outbound: "direct"}]},
            "dns": {"rules": [{"type": "logical", "rules": [rule]}]},
            "a~/b": {stream: transport},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "core.json"
            original = json.dumps(config)
            path.write_text(original)
            before = self.json_scan(tmp, 0)
            self.assertEqual((before["risk"], before["documents"], before["findings"]), ("safe", 1, []))

            rule[checker.SINGBOX_116_MATCH_RESPONSE] = False
            transport[security] = old
            path.write_text(json.dumps(config))
            after = self.json_scan(tmp, 1)
            self.assertEqual((after["risk"], after["checked"], after["errors"]), ("breaking", 1, []))
            self.assertEqual(after["findings"], [
                {"path": path.name, "pointer": f"/dns/rules/0/rules/0/{address_filter}",
                 "catalog": checker.CATALOG_116, "key": address_filter},
                {"path": path.name, "pointer": f"/a~0~1b/{stream}/{security}",
                 "catalog": checker.CATALOG_XRAY, "key": security},
            ])
            self.assertNotIn("192.0.2.0", json.dumps(after))
            path.write_text(original)
            self.assertEqual(self.json_scan(tmp, 0), before)

    def test_multiple_yaml_documents_and_nested_checkouts(self):
        checker = _load(SCRIPT, "check_core_breakage")
        key = checker.SINGBOX_114_REMOVED_KEYS[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for directory in (".ci-policy", ".ci-yueboard", ".claude/worktrees/other"):
                (root / directory).mkdir(parents=True)
                (root / directory / "ignored.json").write_text("{")
            (root / "fixture.yml").write_text(f"version: 1\n---\n{key}: true\n")
            report = self.json_scan(root, 1)
            self.assertEqual(report["documents"], 2)
            self.assertEqual(report["findings"], [
                {"path": "fixture.yml", "pointer": f"/{key}", "key": key, "catalog": checker.CATALOG_114},
            ])

    def test_incomplete_scan_never_passes_or_exposes_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(self.json_scan(root, 2, "--bad")["risk"], "unknown")
            self.assertEqual(self.json_scan(root / "missing", 1)["risk"], "unknown")
            self.assertEqual(self.json_scan(root, 1)["risk"], "unknown")
            (root / "a.json").write_text("{}")
            (root / "nested").mkdir()
            for name, content in (("b.json", b""), ("b.yml", b"k: [secret-value"),
                                  ("b.json", b"\xff"), ("b.yml", b"&cycle [*cycle]")):
                with self.subTest(name=name, content=content):
                    path = root / "nested" / name
                    path.write_bytes(content)
                    report = self.json_scan(root, 1)
                    self.assertEqual((report["risk"], report["findings"]), ("unknown", []))
                    self.assertIn(f"nested/{name}", report["errors"][0])
                    self.assertNotIn("secret-value", json.dumps(report))
                    self.assertNotIn(tmp, json.dumps(report))
                    path.unlink()
            path = root / "nested" / "bad.json"
            path.write_text("{")
            default = subprocess.run([sys.executable, str(SCRIPT), tmp], capture_output=True,
                                     text=True, timeout=15, check=False)
            self.assertEqual((default.returncode, default.stdout), (1, ""))
            self.assertIn(f"{path}: Expecting property name", default.stderr)

    def test_carried_documents_exclude_removed_core_keys(self):
        checker = _load(SCRIPT, "check_core_breakage")
        runner = _load(RUNNER, "run_policy_tests")
        self.assertIn("test_core_breakage", runner.discovered_modules(ROOT / "tests"))
        self.assertIn("R2-05 #483", checker.__doc__ or "")
        self.assertEqual(len(checker.UNAMBIGUOUS), len(set(checker.UNAMBIGUOUS)))

        source = Path(__file__).read_text(encoding="utf-8")
        quoted = list(checker.UNAMBIGUOUS)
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
