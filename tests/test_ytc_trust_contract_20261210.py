"""YTC v7 (2026-12-10): trust plane, transport policy and compat, with mutations.

Each product validates its own side against the central record; a mismatch in
any one product fails only that product's validation (independent deploys).
"""

from __future__ import annotations

import base64
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from native_node_contract.trust import validate_contract_core, validate_trust  # noqa: E402

CONTRACT = json.loads((ROOT / "native-node-contract.json").read_text(encoding="utf-8"))
KEYS = CONTRACT["trust_plane"]["keys"]
# A valid 32-byte Ed25519-shaped key that is in no plane (built, not a literal).
OTHER_KEY = base64.b64encode(bytes(range(32))).decode("ascii")


def _write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def yuelink_files(roster: str = KEYS["roster"], config_key_id: str = "client-config-2026-10") -> dict[str, str]:
    return {
        "lib/shared/trust_roots.dart": (
            f"const String kRosterPubKeyB64 = '{roster}';\n"
            f"const String kClientConfigCurrentKeyId = '{config_key_id}';\n"
            "const String kClientConfigCurrentPubKeyB64 =\n"
            f"    '{KEYS['client-config-2026-10']}';\n"
            "const String kUpdateManifestCurrentKeyId = 'update-manifest-2026-01';\n"
            "const Map<String, String> kUpdateManifestPublicKeysB64 = <String, String>{\n"
            f"  kUpdateManifestCurrentKeyId: '{KEYS['update-manifest-2026-01']}',\n"
            f"  kUpdateManifestNextKeyId: '{KEYS['update-manifest-2026-09']}',\n"
            "};\n"
            "const String kUpdateManifestNextKeyId = 'update-manifest-2026-09';\n"
        ),
        "lib/core/client_config/client_config_service.dart": (
            "this.pubKeyB64 = kClientConfigCurrentPubKeyB64,\n"
            "if (json['key_id'] != kClientConfigCurrentKeyId) {}\n"
            "final payload = await SignedJson.verify(json, pubKeyB64: pubKeyB64);\n"
            "throw const _RejectedConfig(ClientConfigResult.staleVersion);\n"
            "throw const _RejectedConfig(ClientConfigResult.versionConflict);\n"
        ),
        "lib/infrastructure/transport/roster_loader.dart": "pubKeyB64 ?? kRosterPubKeyB64;\n",
        "lib/infrastructure/transport/site_roster_loader.dart": "pubKeyB64 ?? kRosterPubKeyB64;\n",
        "lib/core/transport/reach_probe_uploader.dart": "this.pubKeyB64 = kRosterPubKeyB64,\n",
        "lib/core/profile/unsupported_transport.dart": "return network == 'xhttp' ||\n",
    }


def yueboard_files(key_id: str = "client-config-2026-10", pub: str = KEYS["client-config-2026-10"],
                   floor_gate: bool = True) -> dict[str, str]:
    gate = ("if strings.TrimSpace(os.Getenv(YueLinkFloorEnv)) != YueLinkFloorVersion {\n"
            '\treturn "", false\n}\n') if floor_gate else "return YueLinkFloorVersion, true\n"
    return {
        "internal/modules/clientconfig/clientconfig.go": (
            "const (\n"
            '\tPath         = "/api/v1/client/config"\n'
            f'\tClientConfigKeyID        = "{key_id}"\n'
            f'\tclientConfigPublicKeyB64 = "{pub}"\n'
            ")\n"
        ),
        "internal/modules/subscribe/unsupported_transport.go": (
            'return s != nil && s.Type == "vless" && gs(s.Settings, "network") == "xhttp"\n'
            "func dropXHTTP(servers []*serverRow) []*serverRow {}\n"
        ),
        "internal/platform/config/yuelink_floor.go": gate,
    }


def node_files(hy2: str = '"hysteria", "hysteria2"') -> dict[str, str]:
    return {
        "internal/capability/manifest.go": (
            "var manifests = map[string]Manifest{\n"
            "\tKernelHysteria: {\n\t\tKernel: KernelHysteria,\n\t\tRole: ProfileHY2,\n"
            f"\t\tInboundProtocols: []string{{{hy2}}},\n\t}},\n"
            "\tKernelXray: {\n\t\tKernel: KernelXray,\n\t\tRole: ProfileVLESS,\n"
            '\t\tInboundProtocols: []string{"vless"},\n\t},\n}\n'
        ),
        "internal/kernel/xray/runtime_config_nonvless.go": (
            'if network == "xhttp" || network == "splithttp" {}\n'
        ),
    }


def yueops_files(canonical: str = 'json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")') -> dict[str, str]:
    return {
        "web/api/edge_roster.py": (
            'router = APIRouter(prefix="/client", tags=["edge-roster"])\n'
            '@router.get("/edge-roster")\n@router.get("/site-roster")\n@router.get("/ech-roster")\n'
            f"canonical = {canonical}\n"
            'body = {**payload, "sig": f"ed25519:{sig}"}\n'
        ),
        "web/api/reach_targets.py": (
            'router = APIRouter(prefix="/client/reach", tags=["reach"])\n'
            "from .edge_roster import _get_secret_setting, _sign\n"
            '@router.get("/targets")\n'
        ),
    }


class YtcTrustTest(unittest.TestCase):
    def check(self, kind: str, files: dict[str, str], contract: dict = CONTRACT) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            validate_trust(kind, _write(Path(tmp), files), contract)

    def test_contract_is_v7_and_self_consistent(self) -> None:
        self.assertEqual(CONTRACT["version"], 9)
        validate_contract_core(CONTRACT)
        self.assertEqual(CONTRACT["compat"]["yuelink_serving_floor"], "1.3.106")
        self.assertEqual(sorted(CONTRACT["transport_policy"]["forbidden_transports"]),
                         ["anytls", "tuic", "xhttp"])

    def test_every_product_side_passes(self) -> None:
        self.check("yuelink", yuelink_files())
        self.check("yueboard", yueboard_files())
        self.check("yue-node", node_files())
        self.check("yueops", yueops_files())

    def test_yuelink_with_a_drifted_roster_pin_fails(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "does not trust the .*roster"):
            self.check("yuelink", yuelink_files(roster=OTHER_KEY))

    def test_yuelink_client_config_key_id_drift_fails(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "client-config key id"):
            self.check("yuelink", yuelink_files(config_key_id="client-config-2027-01"))

    def test_yueboard_signing_with_an_untrusted_key_fails(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "public key differs"):
            self.check("yueboard", yueboard_files(pub=OTHER_KEY))
        with self.assertRaisesRegex(RuntimeError, "ClientConfigKeyID"):
            self.check("yueboard", yueboard_files(key_id="client-config-2027-01"))

    def test_yueboard_forced_update_gate_fails(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "forced_update"):
            self.check("yueboard", yueboard_files(floor_gate=False))

    def test_node_serving_a_forbidden_transport_fails(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "capability manifests"):
            self.check("yue-node", node_files(hy2='"hysteria", "hysteria2", "tuic"'))

    def test_yueops_changed_canonical_form_fails(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "canonical form"):
            self.check("yueops", yueops_files(canonical="json.dumps(payload).encode()"))

    def test_core_rejects_shared_keys_forced_update_and_auto_protocol(self) -> None:
        shared = copy.deepcopy(CONTRACT)
        shared["trust_plane"]["planes"]["client-config"].append("roster")
        with self.assertRaisesRegex(RuntimeError, "shared by planes"):
            validate_contract_core(shared)
        forced = copy.deepcopy(CONTRACT)
        forced["compat"]["forced_update"] = True
        with self.assertRaisesRegex(RuntimeError, "forced_update"):
            validate_contract_core(forced)
        auto = copy.deepcopy(CONTRACT)
        auto["transport_policy"]["protocol_choice"] = "auto"
        with self.assertRaisesRegex(RuntimeError, "protocol_choice"):
            validate_contract_core(auto)
        allowed = copy.deepcopy(CONTRACT)
        allowed["transport_policy"]["node_inbound_protocols"]["hy2"].append("tuic")
        with self.assertRaisesRegex(RuntimeError, "forbidden transports"):
            validate_contract_core(allowed)

    def test_rotation_pre_distribution_is_not_lockstep(self) -> None:
        # Next key shipped to the verifier ring first; signer unchanged: every side passes.
        rotated = copy.deepcopy(CONTRACT)
        rotated["trust_plane"]["keys"]["update-manifest-2027-03"] = OTHER_KEY
        rotated["trust_plane"]["planes"]["update-manifest"].append("update-manifest-2027-03")
        self.check("yuelink", yuelink_files(), rotated)
        # Switching the signer before the ring carries the key fails the verifier side only.
        rotated["trust_plane"]["documents"]["update-manifest"]["signing_key"] = "update-manifest-2027-03"
        with self.assertRaisesRegex(RuntimeError, "does not trust the update-manifest"):
            self.check("yuelink", yuelink_files(), rotated)
        self.check("yueboard", yueboard_files(), rotated)

    def test_client_trusting_an_unrecorded_key_fails(self) -> None:
        files = yuelink_files()
        files["lib/shared/trust_roots.dart"] = files["lib/shared/trust_roots.dart"].replace(
            "};", f"  kExtra: '{OTHER_KEY}',\n}};")
        with self.assertRaisesRegex(RuntimeError, "does not record"):
            self.check("yuelink", files)


class YtcCapabilityRegistryTest(unittest.TestCase):
    """YTC v8: negotiated capabilities; absent negotiation code is never a failure."""

    def check(self, kind: str, files: dict[str, str], contract: dict = CONTRACT) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            validate_trust(kind, _write(Path(tmp), files), contract)

    @staticmethod
    def board_caps(served: str = '"caps-v1",\n\t"node-advisory-v1",', contract_ver: int = 8) -> dict[str, str]:
        files = yueboard_files()
        files["internal/modules/clientconfig/capabilities.go"] = (
            "const (\n"
            '\tCapabilitiesPath          = "/api/v1/client/capabilities"\n'
            '\tCapabilitiesHeader        = "X-YueLink-Capabilities"\n'
            f"\tCapabilitiesContract      = {contract_ver}\n"
            ")\n"
            f"var ServedCapabilities = []string{{\n\t{served}\n}}\n"
            'payload := map[string]any{"contract_version": int64(CapabilitiesContract)}\n'
            "body, _, err := signPayload(payload, key, keyID)\n"
        )
        return files

    @staticmethod
    def link_caps(
        advertised: str = "'caps-v1', 'node-advisory-v1'",
        version_guard: str = "if (payload['contract_version'] < 8) {}\n",
    ) -> dict[str, str]:
        files = yuelink_files()
        files["lib/core/capabilities/capability_negotiation.dart"] = (
            f"const List<String> kAdvertisedCapabilities = <String>[{advertised}];\n"
            "this.pubKeyB64 = kClientConfigCurrentPubKeyB64,\n"
            "if (json['key_id'] != kClientConfigCurrentKeyId) {}\n"
            "if (payload['kind'] != 'yueto-capabilities') {}\n"
            f"{version_guard}"
            "if (payload['advertised_digest'] != advertisedDigest) {}\n"
        )
        return files

    def test_products_without_negotiation_still_pass(self) -> None:
        self.check("yueboard", yueboard_files())
        self.check("yuelink", yuelink_files())

    def test_registered_tokens_pass_on_both_sides(self) -> None:
        self.check("yueboard", self.board_caps(contract_ver=8))
        self.check("yueboard", self.board_caps(contract_ver=9))
        self.check("yuelink", self.link_caps(version_guard="if (payload['contract_version'] < 8) {}\n"))
        self.check("yuelink", self.link_caps(version_guard="if (payload['contract_version'] != 8) {}\n"))
        with self.assertRaisesRegex(RuntimeError, "CapabilitiesContract"):
            self.check("yueboard", self.board_caps(contract_ver=7))
        with self.assertRaisesRegex(RuntimeError, "CapabilitiesContract|contract_version"):
            self.check("yuelink", self.link_caps(version_guard="if (payload['contract_version'] != 9) {}\n"))

    def test_board_serving_an_unregistered_token_fails_only_board(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "not in the contract registry"):
            self.check("yueboard", self.board_caps('"caps-v1",\n\t"wallet-v1",'))
        self.check("yuelink", self.link_caps())

    def test_client_advertising_an_unregistered_token_fails(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "not in the contract registry"):
            self.check("yuelink", self.link_caps("'caps-v1', 'auto-protocol-v1'"))

    def test_client_answer_verifier_must_check_kind_and_digest(self) -> None:
        files = self.link_caps()
        files["lib/core/capabilities/capability_negotiation.dart"] = files[
            "lib/core/capabilities/capability_negotiation.dart"].replace(
            "if (payload['advertised_digest'] != advertisedDigest) {}\n", "")
        with self.assertRaisesRegex(RuntimeError, "capability answer verifier"):
            self.check("yuelink", files)

    def test_core_registry_rules(self) -> None:
        bad = copy.deepcopy(CONTRACT)
        bad["capabilities"]["registry"]["Bad Token"] = {"producer": "yueboard", "consumers": ["yuelink"]}
        with self.assertRaisesRegex(RuntimeError, "malformed"):
            validate_contract_core(bad)
        own = copy.deepcopy(CONTRACT)
        own["capabilities"]["registry"]["node-advisory-v1"]["consumers"] = ["yueboard"]
        with self.assertRaisesRegex(RuntimeError, "only by its producer"):
            validate_contract_core(own)
        unsigned = copy.deepcopy(CONTRACT)
        unsigned["trust_plane"]["documents"]["capabilities"]["canonical"] = "known-fields"
        with self.assertRaisesRegex(RuntimeError, "full-object"):
            validate_contract_core(unsigned)


if __name__ == "__main__":
    unittest.main()


class YtcV9MixedAutoGroupTest(unittest.TestCase):
    """YTC v9 (2026-12-16): 悦·自动选择 may mix HY2 and VLESS-Reality (owner 17:01)."""

    def core(self, contract: dict) -> None:
        validate_contract_core(contract)

    def mutated(self, edit) -> dict:
        contract = copy.deepcopy(CONTRACT)
        edit(contract)
        return contract

    def test_v9_records_the_mixed_latency_auto_group(self) -> None:
        auto = CONTRACT["transport_policy"]["auto_select_group"]
        self.assertEqual(CONTRACT["transport_policy"]["protocol_choice"], "user")
        self.assertEqual(auto["type"], "url-test")
        self.assertEqual(auto["selection"], "latency")
        self.assertEqual(sorted(auto["transports"]), ["hy2", "reality"])
        self.assertIs(auto["mixed_protocols"], True)
        self.core(CONTRACT)

    def test_v9_keeps_manual_choice_and_refuses_unknown_values(self) -> None:
        self.core(CONTRACT)
        with self.assertRaisesRegex(RuntimeError, "protocol_choice"):
            self.core(self.mutated(lambda c: c["transport_policy"].update(protocol_choice="auto")))

    def test_v9_requires_the_auto_group(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "auto_select_group is required"):
            self.core(self.mutated(lambda c: c["transport_policy"].pop("auto_select_group")))

    def test_v9_refuses_a_reality_only_auto_group(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "exactly hy2 and reality"):
            self.core(self.mutated(
                lambda c: c["transport_policy"]["auto_select_group"].update(transports=["reality"])))
        with self.assertRaisesRegex(RuntimeError, "mixed_protocols"):
            self.core(self.mutated(
                lambda c: c["transport_policy"]["auto_select_group"].update(mixed_protocols=False)))

    def test_v9_refuses_a_non_latency_auto_group(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "latency url-test"):
            self.core(self.mutated(
                lambda c: c["transport_policy"]["auto_select_group"].update(type="select")))

    def test_forbidden_transports_stay_forbidden(self) -> None:
        for name in ("xhttp", "anytls", "tuic"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(RuntimeError, "missing"):
                    self.core(self.mutated(
                        lambda c, n=name: c["transport_policy"].update(
                            forbidden_transports=[t for t in ("xhttp", "anytls", "tuic") if t != n])))
        with self.assertRaisesRegex(RuntimeError, "exactly hy2 and reality"):
            self.core(self.mutated(
                lambda c: c["transport_policy"]["auto_select_group"].update(
                    transports=["hy2", "reality", "tuic"])))

    def test_pre_v9_contract_keeps_the_v8_rule(self) -> None:
        old = self.mutated(lambda c: c.update(version=8))
        old["transport_policy"].pop("auto_select_group")
        self.core(old)
        old["transport_policy"]["protocol_choice"] = "auto"
        with self.assertRaisesRegex(RuntimeError, "protocol_choice"):
            self.core(old)

    def test_device_proof_stays_observe_only_as_final_state(self) -> None:
        proof = CONTRACT["device_proof"]
        self.assertEqual(proof["capability"], "device-proof-v1")
        self.assertEqual(proof["mode"], "observe-only")
        self.assertIs(proof["final"], True)
        with self.assertRaisesRegex(RuntimeError, "observe-only"):
            self.core(self.mutated(lambda c: c["device_proof"].update(mode="enforce")))

    def test_forced_update_stays_off(self) -> None:
        self.assertIs(CONTRACT["compat"]["forced_update"], False)
