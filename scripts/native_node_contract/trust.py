"""YueTo contract (YTC) v7: trust plane, transport policy and compatibility.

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

from .fragments import read, require

_CANONICAL = ("full-object", "known-fields")
_PRODUCTS = ("yueops", "yueboard", "yuelink", "yue-node", "release-workstation")
_DART_CONST_RE = re.compile(r"const\s+String\s+(\w+)\s*=\s*'([^']*)'\s*;")
_DART_MAP_ENTRY_RE = re.compile(r"(\w+)\s*:\s*'([A-Za-z0-9+/=]+)'")
_GO_CONST_RE = re.compile(r"^\s*(\w+)\s*=\s*\"([^\"]*)\"", re.MULTILINE)


def _fail(message: str) -> None:
    raise RuntimeError(f"YTC: {message}")


def validate_contract_core(contract: dict) -> None:
    """Self-consistency of the central record. Runs for every product kind."""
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
        try:
            raw = base64.b64decode(value, validate=True)
        except (ValueError, TypeError):
            _fail(f"key {key_id} is not base64")
        if len(raw) != 32:
            _fail(f"key {key_id} is not a 32-byte Ed25519 public key")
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
            if key_id not in keys:
                _fail(f"plane {plane} names unknown key {key_id}")
            if key_id in owner:
                # Plane separation: a compromise in one plane must not sign for another.
                _fail(f"key {key_id} is shared by planes {owner[key_id]} and {plane}")
            owner[key_id] = plane
    documents = trust.get("documents")
    if not isinstance(documents, dict) or not documents:
        _fail("trust_plane.documents is required")
    for kind, doc in documents.items():
        plane = doc.get("plane")
        if plane not in planes:
            _fail(f"document {kind} names unknown plane {plane}")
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
    protocols = policy.get("node_inbound_protocols")
    forbidden = policy.get("forbidden_transports")
    if not isinstance(protocols, dict) or not isinstance(forbidden, list) or not forbidden:
        _fail("transport_policy needs node_inbound_protocols and forbidden_transports")
    for profile, allowed in protocols.items():
        bad = sorted(set(allowed) & set(forbidden))
        if bad:
            _fail(f"profile {profile} allows forbidden transports {bad}")
    if policy.get("protocol_choice") != "user":
        _fail("protocol_choice must stay 'user': clients never auto-pick VLESS vs HY2")
    if compat.get("forced_update") is not False:
        _fail("compat.forced_update must be false")
    if not re.fullmatch(r"\d+\.\d+\.\d+", str(compat.get("yuelink_serving_floor", ""))):
        _fail("compat.yuelink_serving_floor must be a semantic version")
    if compat.get("third_party_import") != contract.get("device_identity", {}).get("third_party_import"):
        _fail("compat.third_party_import must match device_identity.third_party_import")


def _documents_verified_by(contract: dict, product: str) -> dict[str, dict]:
    docs = contract["trust_plane"]["documents"]
    return {kind: doc for kind, doc in docs.items() if product in doc["verifiers"]}


def _documents_signed_by(contract: dict, product: str) -> dict[str, dict]:
    docs = contract["trust_plane"]["documents"]
    return {kind: doc for kind, doc in docs.items() if doc["signer"] == product}


def _dart_constants(text: str) -> dict[str, str]:
    return {name: value for name, value in _DART_CONST_RE.findall(text)}


def validate_yuelink_trust(root: Path, contract: dict) -> None:
    trust = contract["trust_plane"]
    keys = trust["keys"]
    roots_path = root / "lib/shared/trust_roots.dart"
    roots = read(roots_path)
    constants = _dart_constants(roots)
    # Verifier rings, as the client actually trusts them.
    roster_ring = {constants.get("kRosterPubKeyB64")}
    config_ring = {constants.get("kClientConfigCurrentPubKeyB64")}
    ring_names = {name: value for name, value in _DART_MAP_ENTRY_RE.findall(roots)}
    update_ring = {value for value in ring_names.values()}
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
    for name in ("kUpdateManifestCurrentKeyId", "kUpdateManifestNextKeyId"):
        if constants.get(name) not in trust["planes"]["update-manifest"]:
            _fail(f"YueLink {name} is not in the contract update-manifest plane")
    require(read(root / "lib/core/client_config/client_config_service.dart"), [
        "this.pubKeyB64 = kClientConfigCurrentPubKeyB64",
        "json['key_id'] != kClientConfigCurrentKeyId",
        "SignedJson.verify(json, pubKeyB64: pubKeyB64)",
        "client config rollback or equivocation",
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


def validate_yueboard_trust(root: Path, contract: dict) -> None:
    trust = contract["trust_plane"]
    signed = _documents_signed_by(contract, "yueboard")
    source = read(root / "internal/modules/clientconfig/clientconfig.go")
    constants = dict(_GO_CONST_RE.findall(source))
    for kind, doc in signed.items():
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
