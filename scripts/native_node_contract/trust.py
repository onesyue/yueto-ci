"""YueTo contract (YTC) v7/v8/v9: trust plane, transport policy, compatibility and
the negotiated capability registry (v8).

The central contract records which product signs which document with which
Ed25519 key, which transports exist, and the compatibility floor. Each product
validates only its own side against that record, so products stay independently
deployable: a signer may use only a key every verifier already trusts, and a key
rotation ships the next key to the verifier ring first (never lockstep).
"""

from __future__ import annotations

import base64
import re
from pathlib import Path
from typing import NoReturn

from .fragments import read, require

_CANONICAL = ("full-object", "known-fields")
_PRODUCTS = ("yueops", "yueboard", "yuelink", "yue-node", "release-workstation")
_DART_CONST_RE = re.compile(r"\bconst\s+String\s+(\w+)\s*=\s*'([^']*)'\s*;")
_DART_INT_CONST_RE = re.compile(r"\b(?:static\s+)?const\s+(?:int\s+)?(\w+)\s*=\s*(-?\d+)\s*;")
_DART_UPDATE_MAP_RE = re.compile(
    r"\bkUpdateManifestPublicKeysB64\s*=\s*(?:const\s+)?"
    r"(?:<\s*String\s*,\s*String\s*>\s*)?\{([^{}]*)\}\s*;"
)
_DART_MAP_ENTRY_RE = re.compile(r"(\w+)\s*:\s*'([A-Za-z0-9+/=]+)'")
_GO_CONST_RE = re.compile(r"^\s*(\w+)\s*=\s*\"([^\"]*)\"", re.MULTILINE)
_GO_INT_CONST_RE = re.compile(r"^\s*(\w+)\s*(?:int(?:64)?\s*)?=\s*(-?\d+)\b", re.MULTILINE)
_CAPABILITIES_FLOOR_VERSION = 8


def _fail(message: str) -> NoReturn:
    raise RuntimeError(f"YTC: {message}")


def validate_contract_core(contract: dict) -> None:
    """Self-consistency of the central record. Runs for every product kind."""
    if not isinstance(contract, dict):
        _fail("contract must be an object")
    trust = contract.get("trust_plane")
    policy = contract.get("transport_policy")
    compat = contract.get("compat")
    if not isinstance(trust, dict) or not isinstance(policy, dict) or not isinstance(compat, dict):
        _fail("trust_plane, transport_policy and compat are required from contract v7")
    if trust.get("algorithm") != "ed25519":
        _fail("trust_plane.algorithm must be ed25519")
    keys = trust.get("keys")
    if not isinstance(keys, dict) or not keys:
        _fail("trust_plane.keys must name at least one key")
    for key_id, value in keys.items():
        if not isinstance(key_id, str) or not key_id.strip() or key_id != key_id.strip():
            _fail("trust_plane.keys contains an invalid key id")
        if not isinstance(value, str):
            _fail(f"key {key_id} is not base64")
        try:
            raw = base64.b64decode(value, validate=True)
        except ValueError:
            _fail(f"key {key_id} is not base64")
        if len(raw) != 32:
            _fail(f"key {key_id} is not a 32-byte Ed25519 public key")
        if base64.b64encode(raw).decode("ascii") != value:
            _fail(f"key {key_id} is not canonical base64")
    if len(set(keys.values())) != len(keys):
        _fail("one public key is registered under two key ids")
    planes = trust.get("planes")
    if not isinstance(planes, dict) or not planes:
        _fail("trust_plane.planes is required")
    owner: dict[str, str] = {}
    for plane, ring in planes.items():
        if not isinstance(ring, list) or not ring:
            _fail(f"plane {plane} has an empty ring")
        for key_id in ring:
            if not isinstance(key_id, str) or key_id not in keys:
                _fail(f"plane {plane} names unknown key {key_id}")
            if key_id in owner:
                # Plane separation: a compromise in one plane must not sign for another.
                _fail(f"key {key_id} is shared by planes {owner[key_id]} and {plane}")
            owner[key_id] = plane
    documents = trust.get("documents")
    if not isinstance(documents, dict) or not documents:
        _fail("trust_plane.documents is required")
    for kind, doc in documents.items():
        if not isinstance(doc, dict):
            _fail(f"document {kind} must be an object")
        plane = doc.get("plane")
        if not isinstance(plane, str) or plane not in planes:
            _fail(f"document {kind} names unknown plane {plane}")
        if not isinstance(doc.get("path"), str) or not doc["path"].strip():
            _fail(f"document {kind} must name a non-blank path")
        if doc.get("signing_key") not in planes[plane]:
            _fail(f"document {kind} signs with a key outside plane {plane}")
        if doc.get("canonical") not in _CANONICAL:
            _fail(f"document {kind} has unknown canonical form {doc.get('canonical')!r}")
        if doc.get("signer") not in _PRODUCTS:
            _fail(f"document {kind} has unknown signer {doc.get('signer')!r}")
        verifiers = doc.get("verifiers")
        if not isinstance(verifiers, list) or not verifiers or any(v not in _PRODUCTS for v in verifiers):
            _fail(f"document {kind} must name known verifiers")
        if doc.get("signer") in verifiers:
            _fail(f"document {kind} is verified only by its own signer")
    for kind, plane in (("edge-roster", "roster"), ("client-config", "client-config"),
                        ("update-manifest", "update-manifest")):
        if kind not in documents or documents[kind]["plane"] != plane:
            _fail(f"trust_plane.documents must bind {kind} to the {plane} plane")
    protocols = policy.get("node_inbound_protocols")
    forbidden = policy.get("forbidden_transports")
    if not isinstance(protocols, dict) or not isinstance(forbidden, list) or not forbidden:
        _fail("transport_policy needs node_inbound_protocols and forbidden_transports")
    missing = sorted({"xhttp", "anytls", "tuic"} - set(forbidden))
    if missing:
        _fail(f"forbidden_transports must keep xhttp, anytls and tuic forbidden (missing {missing})")
    for profile, allowed in protocols.items():
        bad = sorted(set(allowed) & set(forbidden))
        if bad:
            _fail(f"profile {profile} allows forbidden transports {bad}")
    _validate_protocol_choice(contract, policy)
    if compat.get("forced_update") is not False:
        _fail("compat.forced_update must be false")
    if not re.fullmatch(r"\d+\.\d+\.\d+", str(compat.get("yuelink_serving_floor", ""))):
        _fail("compat.yuelink_serving_floor must be a semantic version")
    if compat.get("third_party_import") != contract.get("device_identity", {}).get("third_party_import"):
        _fail("compat.third_party_import must match device_identity.third_party_import")
    validate_capability_registry(contract)


_CAP_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")


# v9: the user still picks a protocol manually (protocol_choice "user"); the
# subscription's 悦·自动选择 group may additionally mix HY2 and VLESS-Reality in
# one latency url-test group (owner 2026-12-16 17:01 SGT, mainstream practice).
_AUTO_GROUP_TRANSPORTS = ("hy2", "reality")
_MIXED_FROM_VERSION = 9


def _validate_protocol_choice(contract: dict, policy: dict) -> None:
    version = contract.get("version")
    if not isinstance(version, int) or isinstance(version, bool):
        _fail("contract version must be an integer")
    choice = policy.get("protocol_choice")
    auto = policy.get("auto_select_group")
    if version < _MIXED_FROM_VERSION:
        if choice != "user":
            _fail("protocol_choice must stay 'user'")
        return
    if choice != "user":
        _fail("protocol_choice must stay 'user': a manual protocol choice stays available")
    if not isinstance(auto, dict):
        _fail("transport_policy.auto_select_group is required from contract v9")
    if auto.get("type") != "url-test" or auto.get("selection") != "latency":
        _fail("auto_select_group must be a latency url-test group")
    transports = auto.get("transports")
    if not isinstance(transports, list) or sorted(transports) != sorted(_AUTO_GROUP_TRANSPORTS):
        _fail("auto_select_group.transports must be exactly hy2 and reality")
    forbidden = set(policy.get("forbidden_transports") or [])
    if forbidden & set(transports):
        _fail("auto_select_group lists a forbidden transport")
    if auto.get("mixed_protocols") is not True:
        _fail("auto_select_group.mixed_protocols must be true (owner 2026-12-16 17:01)")
    _validate_device_proof(contract)


def _validate_device_proof(contract: dict) -> None:
    """Device proof (device-proof-v1) stays observe-only; that is its final state."""
    proof = contract.get("device_proof")
    if proof is None:
        return
    if not isinstance(proof, dict) or proof.get("capability") != "device-proof-v1":
        _fail("device_proof must describe capability device-proof-v1")
    if proof.get("mode") != "observe-only":
        _fail("device_proof.mode must stay observe-only: enforcement would change device-limit behaviour")


def validate_capability_registry(contract: dict) -> None:
    """YTC v8: one registry of negotiated capabilities, answered by a signed document."""
    caps = contract.get("capabilities")
    if caps is None:
        return
    if not isinstance(caps, dict) or caps.get("request_header") != "X-YueLink-Capabilities":
        _fail("capabilities.request_header must be X-YueLink-Capabilities")
    document = contract["trust_plane"]["documents"].get(caps.get("answer_document"))
    if document is None or document.get("canonical") != "full-object":
        _fail("capabilities.answer_document must name a full-object signed document")
    registry = caps.get("registry")
    if not isinstance(registry, dict) or not registry:
        _fail("capabilities.registry must name at least one capability")
    for token, entry in registry.items():
        if not _CAP_TOKEN_RE.fullmatch(token):
            _fail(f"capability token {token!r} is malformed")
        if not isinstance(entry, dict) or entry.get("producer") not in _PRODUCTS:
            _fail(f"capability {token} has an unknown producer")
        consumers = entry.get("consumers")
        if not isinstance(consumers, list) or not consumers or any(c not in _PRODUCTS for c in consumers):
            _fail(f"capability {token} must name known consumers")
        if entry["producer"] in consumers:
            _fail(f"capability {token} is consumed only by its producer")
    if "caps-v1" not in registry or registry["caps-v1"]["producer"] != document["signer"]:
        _fail("caps-v1 must be registered and produced by the answer document's signer")


def _registry(contract: dict) -> dict:
    return (contract.get("capabilities") or {}).get("registry") or {}


def _check_tokens(tokens: list[str], contract: dict, product: str, role: str) -> None:
    registry = _registry(contract)
    for token in tokens:
        entry = registry.get(token)
        if entry is None:
            _fail(f"{product} {role} capability {token!r} is not in the contract registry")
        if role == "serves" and entry["producer"] != product:
            _fail(f"{product} serves {token!r} but the registry names producer {entry['producer']}")
        if role == "advertises" and product not in entry["consumers"]:
            _fail(f"{product} advertises {token!r} but is not a registered consumer")


def _documents_verified_by(contract: dict, product: str) -> dict[str, dict]:
    docs = contract["trust_plane"]["documents"]
    return {kind: doc for kind, doc in docs.items() if product in doc["verifiers"]}


def _documents_signed_by(contract: dict, product: str) -> dict[str, dict]:
    docs = contract["trust_plane"]["documents"]
    return {kind: doc for kind, doc in docs.items() if doc["signer"] == product}


def _dart_constants(text: str) -> dict[str, str]:
    constants: dict[str, str] = {}
    for name, value in _DART_CONST_RE.findall(text):
        if name in constants:
            _fail(f"YueLink trust_roots.dart repeats {name}")
        constants[name] = value
    return constants


def _update_ring(roots: str, constants: dict[str, str], trust: dict) -> set[str]:
    """Bind each shipped key to its ID. Future contract keys need not ship yet."""
    maps = _DART_UPDATE_MAP_RE.findall(roots)
    if len(maps) != 1:
        _fail("YueLink trust_roots.dart must define one kUpdateManifestPublicKeysB64 map")
    entries = maps[0].strip().removesuffix(",").split(",")
    shipped: dict[str, str] = {}
    for entry in entries:
        match = _DART_MAP_ENTRY_RE.fullmatch(entry.strip())
        if not match:
            _fail("YueLink trust_roots.dart has a malformed update-manifest entry")
        name, value = match.groups()
        key_id = constants.get(name)
        if key_id is None or key_id not in trust["planes"]["update-manifest"]:
            _fail(f"YueLink {name} names an update-manifest key that the contract does not record")
        if key_id in shipped:
            _fail(f"YueLink trust_roots.dart repeats update-manifest key {key_id}")
        if value != trust["keys"][key_id]:
            _fail(f"YueLink update-manifest public key differs from the contract for {key_id}")
        shipped[key_id] = value
    for name in ("kUpdateManifestCurrentKeyId", "kUpdateManifestNextKeyId"):
        if constants.get(name) not in shipped:
            _fail(f"YueLink trust_roots.dart is missing the update-manifest key for {name}")
    if constants["kUpdateManifestCurrentKeyId"] == constants["kUpdateManifestNextKeyId"]:
        _fail("YueLink current and next update-manifest key ids must be distinct")
    return set(shipped.values())


def _check_yuelink_capabilities_version(text: str) -> None:
    stripped = re.sub(r"('[^'\n]*')|//[^\n]*|/\*.*?\*/", r"\1", text, flags=re.DOTALL)
    int_consts = {name: int(raw) for name, raw in _DART_INT_CONST_RE.findall(stripped)}
    aliases = {r"payload\[\s*['\"]contract_version['\"]\s*\]"}
    for match in re.finditer(
        r"\b(?:final|int|var|Object\?)\s+(\w+)\s*=\s*payload\[\s*['\"]contract_version['\"]\s*\]",
        stripped,
    ):
        aliases.add(rf"\b{re.escape(match.group(1))}\b")
    lhs_pattern = "(?:" + "|".join(sorted(aliases)) + ")"
    checks = re.findall(
        rf"{lhs_pattern}\s*(!=|<=|>=|<|>)\s*(-?\d+|[A-Za-z_]\w*)",
        stripped,
    )
    if not checks:
        _fail("YueLink capability negotiation must check payload['contract_version']")
    parsed: list[tuple[str, int]] = []
    for op, token in checks:
        if re.fullmatch(r"-?\d+", token):
            bound = int(token)
        elif token in int_consts:
            bound = int_consts[token]
        else:
            _fail(f"YueLink contract_version check references non-constant {token!r}")
        parsed.append((op, bound))

    def rejected(version: int) -> bool:
        for op, bound in parsed:
            if (
                (op == "!=" and version != bound)
                or (op == "<" and version < bound)
                or (op == "<=" and version <= bound)
                or (op == ">" and version > bound)
                or (op == ">=" and version >= bound)
            ):
                return True
        return False

    if not rejected(_CAPABILITIES_FLOOR_VERSION - 1):
        _fail(
            f"YueLink capability negotiation must reject contract_version < {_CAPABILITIES_FLOOR_VERSION}"
        )
    if rejected(_CAPABILITIES_FLOOR_VERSION):
        _fail(
            f"YueLink capability negotiation must accept CapabilitiesContract = {_CAPABILITIES_FLOOR_VERSION}"
        )


def _check_yueboard_capabilities_version(text: str, contract: dict) -> None:
    stripped = re.sub(r'("[^"\n]*")|//[^\n]*|/\*.*?\*/', r"\1", text, flags=re.DOTALL)
    int_consts = {name: int(raw) for name, raw in _GO_INT_CONST_RE.findall(stripped)}
    board_version = int_consts.get("CapabilitiesContract")
    if board_version is None:
        _fail("YueBoard capabilities.go must define integer CapabilitiesContract")
    max_version = contract.get("version")
    if not isinstance(max_version, int) or isinstance(max_version, bool):
        _fail("contract version must be an integer")
    if board_version < _CAPABILITIES_FLOOR_VERSION or board_version > max_version:
        _fail(
            f"YueBoard CapabilitiesContract = {board_version} must satisfy "
            f"{_CAPABILITIES_FLOOR_VERSION} <= CapabilitiesContract <= {max_version}"
        )
    if not re.search(r'"contract_version"\s*:\s*(?:int64\(\s*)?CapabilitiesContract\b', stripped):
        _fail("YueBoard capabilities payload must bind contract_version to CapabilitiesContract")


def validate_yuelink_trust(root: Path, contract: dict) -> None:
    trust = contract["trust_plane"]
    keys = trust["keys"]
    roots_path = root / "lib/shared/trust_roots.dart"
    roots = read(roots_path)
    # Ignore commented-out declarations without treating '//' inside base64 as a comment.
    roots = re.sub(r"('[^'\n]*')|//[^\n]*|/\*.*?\*/", r"\1", roots, flags=re.DOTALL)
    constants = _dart_constants(roots)
    # Verifier rings, as the client actually trusts them.
    roster_ring = {constants.get("kRosterPubKeyB64")}
    config_ring = {constants.get("kClientConfigCurrentPubKeyB64")}
    update_ring = _update_ring(roots, constants, trust)
    rings = {"roster": roster_ring, "client-config": config_ring, "update-manifest": update_ring}
    for kind, doc in _documents_verified_by(contract, "yuelink").items():
        ring = rings.get(doc["plane"])
        if ring is None:
            _fail(f"YueLink has no trust ring for plane {doc['plane']} ({kind})")
        if keys[doc["signing_key"]] not in ring:
            _fail(f"YueLink does not trust the {kind} signing key {doc['signing_key']}")
    # Every key the client trusts must be registered: no unrecorded trust roots.
    registered = set(keys.values())
    for plane, ring in rings.items():
        unknown = ring - registered
        if unknown:
            _fail(f"YueLink trusts a {plane} key that the contract does not record")
    config_key_id = constants.get("kClientConfigCurrentKeyId")
    signing = trust["documents"]["client-config"]["signing_key"]
    if config_key_id != signing:
        _fail(f"YueLink client-config key id {config_key_id!r} != contract {signing!r}")
    require(read(root / "lib/core/client_config/client_config_service.dart"), [
        "this.pubKeyB64 = kClientConfigCurrentPubKeyB64",
        "json['key_id'] != kClientConfigCurrentKeyId",
        "SignedJson.verify(json, pubKeyB64: pubKeyB64)",
        "ClientConfigResult.staleVersion",
        "ClientConfigResult.versionConflict",
    ], "YueLink client config verifier")
    for rel in (
        "lib/infrastructure/transport/roster_loader.dart",
        "lib/infrastructure/transport/site_roster_loader.dart",
        "lib/core/transport/reach_probe_uploader.dart",
    ):
        require(read(root / rel), ["kRosterPubKeyB64"], f"YueLink roster verifier {rel}")
    require(read(root / "lib/core/profile/unsupported_transport.dart"), [
        "network == 'xhttp'",
    ], "YueLink XHTTP refusal")
    negotiation = root / "lib/core/capabilities/capability_negotiation.dart"
    if negotiation.exists():
        text = read(negotiation)
        require(text, [
            "pubKeyB64 = kClientConfigCurrentPubKeyB64",
            "json['key_id'] != kClientConfigCurrentKeyId",
            "payload['kind'] != 'yueto-capabilities'",
            "payload['advertised_digest'] != advertisedDigest",
        ], "YueLink capability answer verifier")
        _check_yuelink_capabilities_version(text)
        block = re.search(r"const List<String> kAdvertisedCapabilities = <String>\[([^\]]*)\]", text)
        if block is None:
            _fail("YueLink kAdvertisedCapabilities list not found")
        _check_tokens(re.findall(r"'([^']+)'", block.group(1)), contract, "yuelink", "advertises")


def validate_yueboard_trust(root: Path, contract: dict) -> None:
    trust = contract["trust_plane"]
    signed = _documents_signed_by(contract, "yueboard")
    source = read(root / "internal/modules/clientconfig/clientconfig.go")
    constants = dict(_GO_CONST_RE.findall(source))
    capabilities_path = root / "internal/modules/clientconfig/capabilities.go"
    for kind, doc in signed.items():
        if kind == "capabilities":
            # Absent file = Board does not negotiate yet (today's behaviour), never a failure.
            if capabilities_path.exists():
                text = read(capabilities_path)
                require(text, [
                    f'CapabilitiesPath          = "{doc["path"]}"',
                    "body, _, err := signPayload(payload, key, keyID)",
                    'CapabilitiesHeader        = "X-YueLink-Capabilities"',
                ], "YueBoard capability negotiation signer")
                _check_yueboard_capabilities_version(text, contract)
                block = re.search(r"var ServedCapabilities = \[\]string\{([^}]*)\}", text)
                if block is None:
                    _fail("YueBoard ServedCapabilities list not found")
                served = re.findall(r'"([^"]+)"', block.group(1))
                _check_tokens(served, contract, "yueboard", "serves")
            continue
        if kind != "client-config":
            _fail(f"no YueBoard anchor is defined for signed document {kind}")
        if constants.get("ClientConfigKeyID") != doc["signing_key"]:
            _fail("YueBoard ClientConfigKeyID differs from the contract signing key")
        if constants.get("clientConfigPublicKeyB64") != trust["keys"][doc["signing_key"]]:
            _fail("YueBoard client-config public key differs from the contract")
        require(source, [f'Path         = "{doc["path"]}"'], "YueBoard client config path")
    require(read(root / "internal/modules/subscribe/unsupported_transport.go"), [
        'gs(s.Settings, "network") == "xhttp"',
        "func dropXHTTP(",
    ], "YueBoard XHTTP delivery backstop")
    # No forced update: the YueLink floor gate stays off unless explicitly set.
    require(read(root / "internal/platform/config/yuelink_floor.go"), [
        "strings.TrimSpace(os.Getenv(YueLinkFloorEnv)) != YueLinkFloorVersion",
        'return "", false',
    ], "YueBoard YueLink floor gate is env-gated (forced_update=false)")


def validate_yueops_trust(root: Path, contract: dict) -> None:
    signed = _documents_signed_by(contract, "yueops")
    roster = read(root / "web/api/edge_roster.py")
    reach = read(root / "web/api/reach_targets.py")
    require(roster, [
        'router = APIRouter(prefix="/client"',
        'json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")',
        '"sig": f"ed25519:{sig}"',
    ], "YueOps roster signer canonical form")
    require(reach, [
        'router = APIRouter(prefix="/client/reach"',
        "from .edge_roster import _get_secret_setting, _sign",
    ], "YueOps reach-target signer")
    texts = {"/api/client/": roster, "/api/client/reach/": reach}
    for kind, doc in signed.items():
        path = doc["path"]
        tail = path.rsplit("/", 1)[-1]
        prefix = path[: len(path) - len(tail)]
        if prefix not in texts:
            _fail(f"no YueOps router for {kind} at {path}")
        require(texts[prefix], [f'@router.get("/{tail}")'], f"YueOps {kind} route")


def validate_node_trust(root: Path, contract: dict) -> None:
    manifest = read(root / "internal/capability/manifest.go")
    protocols = contract["transport_policy"]["node_inbound_protocols"]
    found = re.findall(r"Role:\s*Profile(\w+),\s*InboundProtocols:\s*\[\]string\{([^}]*)\}",
                       re.sub(r"\s+", " ", manifest))
    declared = {role.lower(): sorted(p.strip().strip('"') for p in body.split(",") if p.strip())
                for role, body in found}
    expected = {profile: sorted(allowed) for profile, allowed in protocols.items()}
    if declared != expected:
        _fail(f"yue-node capability manifests {declared} != contract {expected}")
    forbidden = set(contract["transport_policy"]["forbidden_transports"])
    for profile, allowed in declared.items():
        if forbidden & set(allowed):
            _fail(f"yue-node profile {profile} serves a forbidden transport")
    require(read(root / "internal/kernel/xray/runtime_config_nonvless.go"), [
        'network == "xhttp" || network == "splithttp"',
    ], "yue-node XHTTP refusal")


VALIDATORS = {
    "yuelink": validate_yuelink_trust,
    "yueboard": validate_yueboard_trust,
    "yueops": validate_yueops_trust,
    "yue-node": validate_node_trust,
}


def validate_trust(kind: str, root: Path, contract: dict) -> None:
    validate_contract_core(contract)
    VALIDATORS[kind](root, contract)
