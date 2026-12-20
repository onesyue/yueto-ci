#!/usr/bin/env python3
"""Fail when a carried document reintroduces removed core config keys.

The lists below are the only copies of those key names. Tests import them.

sing-box keys already gone by 1.14.0 come from the upstream deprecated list
and migration notes: legacy DNS server fields (removed in 1.14.0), GeoIP and
Geosite rule-database fields (removed in 1.12.0), and inet4-style TUN fields
(removed in 1.12.0). sing-box 1.16.0 removals are the fields deprecated in
1.14.0/1.15.0: inline ``tls.acme``, Hysteria v1 window and MTU tunables, and
the DNS-rule leftovers named in that deprecation list. Xray 26.x keys are the
config fields the 26.1.23 and 26.2.6 release notes remove, plus the transports
and legacy XTLS value that v26.11.9 still rejects with PrintRemovedFeatureError.

Sibling subscribe and clientconfig coverage waits for a pin (R2-05 #483).
This checker scans JSON and YAML documents already in the checkout. It does
not clone yueboard, yuelink, or yue-node.

Usage: check_core_breakage.py [--json] [ROOT]
With --json, report only catalog counts and skipped input categories.
"""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

# Removed by sing-box 1.14.0 (legacy DNS) or already removed in 1.12.0 and
# still rejected by the 1.14 line the fleet pins (GeoIP, Geosite, inet4 TUN).
SINGBOX_114_REMOVED_KEYS = (
    "address_resolver",
    "address_strategy",
    "inet4_address",
    "inet6_address",
    "inet4_route_address",
    "inet6_route_address",
    "inet4_route_exclude_address",
    "inet6_route_exclude_address",
    "geoip",
    "geosite",
    "source_geoip",
    "source_geosite",
)

# Announced for removal in sing-box 1.16.0. ``strategy`` is also the legacy
# DNS-server field removed with the 1.14 server format; one spelling.
SINGBOX_DNS_STRATEGY = "strategy"
SINGBOX_DNS_RULE_OUTBOUND = "outbound"
SINGBOX_116_ANNOUNCED_KEYS = (
    "recv_window_conn",
    "recv_window",
    "recv_window_client",
    "max_conn_client",
    "disable_mtu_discovery",
    "rule_set_ip_cidr_accept_empty",
    "independent_cache",
    "store_rdrc",
    "download_detour",
)
SINGBOX_116_DNS_RULE_KEYS = (
    SINGBOX_DNS_RULE_OUTBOUND,
    SINGBOX_DNS_STRATEGY,
)
SINGBOX_116_DNS_ADDRESS_FILTER_KEYS = (
    "ip_cidr",
    "ip_is_private",
)
SINGBOX_116_MATCH_RESPONSE = "match_response"
SINGBOX_116_TLS_PARENT = "tls"
SINGBOX_116_TLS_ACME = "acme"

# Legacy DNS server object. ``type`` is the 1.14 server discriminator.
SINGBOX_114_DNS_SERVER_ADDRESS = "address"
SINGBOX_114_DNS_SERVER_TYPE = "type"
SINGBOX_114_DNS_SERVER_DETOUR = "detour"

# Xray-core 26.x. Transport and security checks compare values, not new keys.
XRAY_26_REMOVED_KEYS = (
    "allowInsecure",
    "pinnedPeerCertificateChainSha256",
    "pinnedPeerCertificatePublicKeySha256",
    "proxySettings",
)
XRAY_26_STREAM_SETTINGS = "streamSettings"
XRAY_26_NETWORK = "network"
XRAY_26_REMOVED_TRANSPORTS = (
    "http",
    "quic",
)
XRAY_26_SECURITY = "security"
XRAY_26_REMOVED_SECURITY = "xtls"

CATALOG_114 = "singbox_114_removed"
CATALOG_116 = "singbox_116_announced"
CATALOG_XRAY = "xray_26_removed"

DOCUMENT_SUFFIXES = (
    ".json",
    ".yaml",
    ".yml",
)
SKIP_DIRECTORIES = (
    ".git",
    ".lane",
    "__pycache__",
)

UNAMBIGUOUS = {
    key: CATALOG_114 for key in SINGBOX_114_REMOVED_KEYS
}
UNAMBIGUOUS.update({key: CATALOG_116 for key in SINGBOX_116_ANNOUNCED_KEYS})
UNAMBIGUOUS.update({key: CATALOG_XRAY for key in XRAY_26_REMOVED_KEYS})


class ScanError(Exception):
    """A carried document could not be parsed, so the check cannot pass."""

    def __init__(self, message: str, category: str):
        super().__init__(message)
        self.category = category


@dataclass
class ScanStats:
    documents: int = 0
    violations: Counter[str] = field(default_factory=Counter)
    skipped_inputs: Counter[str] = field(default_factory=Counter)

    def emit(self, status: str) -> None:
        print(json.dumps({
            "status": status,
            "documents": self.documents,
            "checked_rules": [CATALOG_114, CATALOG_116, CATALOG_XRAY] if self.documents else [],
            "violations": self.violations,
            "skipped_inputs": self.skipped_inputs,
        }, sort_keys=True))


@dataclass(frozen=True)
class Finding:
    path: str
    pointer: str
    key: str
    catalog: str

    def format(self) -> str:
        return f"{self.path}:{self.pointer} {self.key} {self.catalog}"


def _escape(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _is_dns_server(pointer: str) -> bool:
    if not pointer.startswith("/dns/servers/"):
        return False
    rest = pointer.removeprefix("/dns/servers/")
    return rest.isdigit()


def _is_dns_rule(pointer: str) -> bool:
    if not pointer.startswith("/dns/rules/"):
        return False
    rest = pointer.removeprefix("/dns/rules/")
    return rest.isdigit()


def _under_tls(pointer: str) -> bool:
    return pointer == f"/{SINGBOX_116_TLS_PARENT}" or pointer.endswith(
        f"/{SINGBOX_116_TLS_PARENT}"
    )


def _under_stream_settings(pointer: str) -> bool:
    parent = XRAY_26_STREAM_SETTINGS
    return pointer == f"/{parent}" or pointer.endswith(f"/{parent}")


def match_object(node: dict, pointer: str, relpath: str) -> list[Finding]:
    """Return removed keys on this object. Nested objects are separate calls."""
    found: list[Finding] = []
    for key in node:
        catalog = UNAMBIGUOUS.get(key)
        if catalog is not None:
            found.append(Finding(relpath, f"{pointer}/{_escape(key)}", key, catalog))

    if _is_dns_server(pointer):
        legacy = SINGBOX_114_DNS_SERVER_TYPE not in node
        if SINGBOX_114_DNS_SERVER_ADDRESS in node:
            found.append(Finding(
                relpath,
                f"{pointer}/{SINGBOX_114_DNS_SERVER_ADDRESS}",
                SINGBOX_114_DNS_SERVER_ADDRESS,
                CATALOG_114,
            ))
        if legacy and SINGBOX_DNS_STRATEGY in node:
            found.append(Finding(
                relpath,
                f"{pointer}/{SINGBOX_DNS_STRATEGY}",
                SINGBOX_DNS_STRATEGY,
                CATALOG_114,
            ))
        if (
            legacy
            and SINGBOX_114_DNS_SERVER_ADDRESS in node
            and SINGBOX_114_DNS_SERVER_DETOUR in node
        ):
            found.append(Finding(
                relpath,
                f"{pointer}/{SINGBOX_114_DNS_SERVER_DETOUR}",
                SINGBOX_114_DNS_SERVER_DETOUR,
                CATALOG_114,
            ))

    if _under_tls(pointer) and SINGBOX_116_TLS_ACME in node:
        found.append(Finding(
            relpath,
            f"{pointer}/{SINGBOX_116_TLS_ACME}",
            SINGBOX_116_TLS_ACME,
            CATALOG_116,
        ))

    if _is_dns_rule(pointer):
        for key in SINGBOX_116_DNS_RULE_KEYS:
            if key in node:
                found.append(Finding(relpath, f"{pointer}/{key}", key, CATALOG_116))
        if node.get(SINGBOX_116_MATCH_RESPONSE) is not True:
            for key in SINGBOX_116_DNS_ADDRESS_FILTER_KEYS:
                if key in node:
                    found.append(Finding(relpath, f"{pointer}/{key}", key, CATALOG_116))

    if _under_stream_settings(pointer):
        network = node.get(XRAY_26_NETWORK)
        if isinstance(network, str) and network in XRAY_26_REMOVED_TRANSPORTS:
            found.append(Finding(
                relpath,
                f"{pointer}/{XRAY_26_NETWORK}",
                XRAY_26_NETWORK,
                CATALOG_XRAY,
            ))

    if node.get(XRAY_26_SECURITY) == XRAY_26_REMOVED_SECURITY:
        found.append(Finding(
            relpath,
            f"{pointer}/{XRAY_26_SECURITY}",
            XRAY_26_SECURITY,
            CATALOG_XRAY,
        ))
    return found


def findings_in(node: object, pointer: str, relpath: str) -> list[Finding]:
    found: list[Finding] = []
    if isinstance(node, dict):
        found.extend(match_object(node, pointer, relpath))
        for key, value in node.items():
            found.extend(findings_in(value, f"{pointer}/{_escape(str(key))}", relpath))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found.extend(findings_in(value, f"{pointer}/{index}", relpath))
    return found


def _invalid_number(_value: str) -> None:
    raise ValueError("non-finite JSON number")


def iter_documents(path: Path) -> Iterator[object]:
    suffix = path.suffix.lower()
    try:
        if not path.is_file():
            raise ScanError(f"{path}: expected a regular file", "unreadable")
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            return
        if suffix == ".json":
            yield json.loads(text, parse_constant=_invalid_number)
            return
        yield from yaml.safe_load_all(text)
    except OSError as error:
        raise ScanError(str(error), "unreadable") from error
    except UnicodeError as error:
        raise ScanError(f"{path}: {error}", "encoding") from error
    # Explicit YAML scalar tags can fail inside the bool, int and timestamp
    # constructors before PyYAML turns the failure into a YAMLError.
    except (ValueError, OverflowError, LookupError, AttributeError, yaml.YAMLError) as error:
        category = "invalid_json" if suffix == ".json" else "invalid_yaml"
        raise ScanError(f"{path}: {error}", category) from error


def _walk_error(error: OSError) -> None:
    raise ScanError(str(error), "unreadable") from error


def scan_root(root: Path, *, stats: ScanStats | None = None) -> tuple[list[Finding], int]:
    findings: list[Finding] = []
    stats = stats if stats is not None else ScanStats()
    for dirpath, dirnames, filenames in os.walk(root, onerror=_walk_error):
        directories = len(dirnames)
        dirnames[:] = [
            name for name in dirnames
            if name not in SKIP_DIRECTORIES and not (Path(dirpath) / name).is_symlink()
        ]
        if len(dirnames) < directories:
            stats.skipped_inputs["directory"] += directories - len(dirnames)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.suffix.lower() not in DOCUMENT_SUFFIXES:
                stats.skipped_inputs["unsupported"] += 1
                continue
            relpath = path.relative_to(root).as_posix()
            seen = False
            try:
                for document in iter_documents(path):
                    seen = True
                    if document is None:
                        stats.skipped_inputs["null"] += 1
                        continue
                    matches = findings_in(document, "", relpath)
                    stats.documents += 1
                    stats.violations.update(item.catalog for item in matches)
                    findings.extend(matches)
            except RecursionError as error:
                raise ScanError(f"{path}: recursive or deeply nested document", "nesting") from error
            if not seen:
                stats.skipped_inputs["empty"] += 1
    return findings, stats.documents


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    stats = ScanStats()
    as_json = "--json" in args
    if as_json:
        args.remove("--json")
    if len(args) > 1 or (as_json and args and args[0].startswith("-")):
        if as_json:
            stats.violations["usage"] = 1
            stats.emit("error")
        else:
            print("usage: check_core_breakage.py [ROOT]", file=sys.stderr)
        return 2
    root = Path(args[0]) if args else ROOT
    try:
        findings, documents = scan_root(root, stats=stats)
    except ScanError as error:
        if as_json:
            stats.violations[error.category] += 1
            stats.emit("error")
        else:
            print(str(error), file=sys.stderr)
        return 1
    if as_json:
        stats.emit("rejected" if findings else "accepted")
        return int(bool(findings))
    if findings:
        for item in findings:
            print(item.format(), file=sys.stderr)
        print(f"core breakage: {len(findings)} removed keys", file=sys.stderr)
        return 1
    print(
        f"core breakage ok: documents={documents} "
        f"keys={len(UNAMBIGUOUS)} findings=0"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
