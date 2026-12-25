#!/usr/bin/env python3
"""Audit live production image digests from signed release.yaml without rebuilding.

Authenticates ``release.yaml`` against ``release.yaml.asc`` with ``gpgv`` and
the repository-local owner keyring (``policy/yueops-owner.gpg`` +
``policy/yueops-owner-signers.json``), parses ``desired.production`` for all
five shipped production services, rejects malformed ledgers or mutable tags,
optionally downloads and verifies signed CycloneDX SBOM attestations via
``cosign download attestation``, and scans the exact running production digests
for fixed HIGH/CRITICAL vulnerabilities with ``trivy`` or ``osv-scanner``.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

import yaml

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import (  # noqa: E402
    CYCLONEDX_BOM_PREDICATE,
    GITHUB_API_ORIGIN,
    GITHUB_HTTP_TIMEOUT_SECONDS,
    GPGV_TIMEOUT_SECONDS,
    SCAN_COMMAND_TIMEOUT_SECONDS,
    TRIVY_ACTION_TIMEOUT_MINUTES,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_POLICY_DIR = ROOT / "policy"
DEFAULT_SERVICES_JSON = ROOT / "services.json"
DEFAULT_TRIVY_IGNORE = ROOT / ".trivyignore"
YUETO_REPO = "onesyue/yueto"
REGISTRY_PREFIX = "ghcr.io/onesyue"
EXPECTED_SERVICES = (
    "yueboard",
    "yue-node",
    "yueops-web",
    "yue-bot",
    "checkin-api",
)
HEX40 = re.compile(r"^[0-9a-f]{40}$")
IMMUTABLE_DIGEST = re.compile(r"^sha256:(?!0{64})[0-9a-f]{64}$")
TRIVY_TIMEOUT_FLAG = f"{TRIVY_ACTION_TIMEOUT_MINUTES}m"
TRIVY_TIMEOUT_SECONDS = TRIVY_ACTION_TIMEOUT_MINUTES * 60

Runner = Callable[..., subprocess.CompletedProcess[str]]


class AuditError(Exception):
    """Fail-closed infrastructure, signature, schema, or attestation error."""


class _StrictSafeLoader(yaml.SafeLoader):
    """Reject duplicate mapping keys and YAML merge keys."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key == "<<" or key in seen:
                raise yaml.YAMLError(f"duplicate or merge YAML key: {key!r}")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def _load_sibling_module(module_name: str, filename: str):
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise AuditError(f"live-sbom-audit: cannot load {filename}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _clean_gpg_env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "LC_ALL": "C",
    }


def verify_release_signature(
    yaml_bytes: bytes,
    sig_bytes: bytes,
    policy_dir: Path = DEFAULT_POLICY_DIR,
) -> None:
    """Authenticate release.yaml against release.yaml.asc using policy/yueops-owner.gpg."""
    if not yaml_bytes or not sig_bytes:
        raise AuditError("live-sbom-audit: release.yaml or signature payload is empty")
    try:
        signers_raw = (policy_dir / "yueops-owner-signers.json").read_text(encoding="utf-8")
        policy = json.loads(signers_raw)
        keyring = (policy_dir / "yueops-owner.gpg").read_bytes()
    except (OSError, json.JSONDecodeError) as exc:
        raise AuditError("live-sbom-audit: trusted owner keyring is unreadable") from exc
    if (
        not isinstance(policy, dict)
        or type(policy.get("schema")) is not int
        or policy["schema"] != 1
        or not keyring
        or hashlib.sha256(keyring).hexdigest() != policy.get("keyring_sha256")
    ):
        raise AuditError("live-sbom-audit: trusted owner keyring digest mismatch")
    gpgv = shutil.which("gpgv")
    if gpgv is None:
        raise AuditError("live-sbom-audit: gpgv is not on PATH")
    with tempfile.TemporaryDirectory(prefix="yueto-release-sig-") as tmp:
        home = Path(tmp)
        keyring_path = home / "keyring.gpg"
        sig_path = home / "release.yaml.asc"
        data_path = home / "release.yaml"
        keyring_path.write_bytes(keyring)
        sig_path.write_bytes(sig_bytes)
        data_path.write_bytes(yaml_bytes)
        try:
            proc = subprocess.run(
                [
                    gpgv,
                    "--homedir",
                    str(home),
                    "--keyring",
                    str(keyring_path),
                    "--status-fd",
                    "1",
                    str(sig_path),
                    str(data_path),
                ],
                env=_clean_gpg_env(home),
                capture_output=True,
                text=True,
                timeout=GPGV_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AuditError("live-sbom-audit: gpgv timed out") from exc
    valid = [
        line.split()
        for line in proc.stdout.splitlines()
        if line.startswith("[GNUPG:] VALIDSIG ")
    ]
    if (
        proc.returncode != 0
        or len(valid) != 1
        or len(valid[0]) < 12
        or valid[0][2] != policy.get("signer")
        or valid[0][-1] != policy.get("primary")
    ):
        raise AuditError("live-sbom-audit: release.yaml OpenPGP signature verification failed")


def _load_service_platforms(services_json: Path) -> dict[str, list[str]]:
    try:
        entries = json.loads(services_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AuditError("live-sbom-audit: services.json is unreadable") from exc
    if not isinstance(entries, list) or not entries:
        raise AuditError("live-sbom-audit: services.json must be a non-empty list")
    platforms_by_service: dict[str, list[str]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise AuditError("live-sbom-audit: services.json entry must be an object")
        name = entry.get("service")
        raw_platforms = entry.get("platforms")
        if not isinstance(name, str) or name in platforms_by_service:
            raise AuditError("live-sbom-audit: duplicate or missing service in services.json")
        if not isinstance(raw_platforms, str) or not raw_platforms.strip():
            raise AuditError(f"live-sbom-audit: {name} has no declared platforms")
        parts = [item.strip() for item in raw_platforms.split(",") if item.strip()]
        if not parts or any(part not in {"linux/amd64", "linux/arm64"} for part in parts):
            raise AuditError(f"live-sbom-audit: {name} has unsupported platforms")
        platforms_by_service[name] = parts
    if set(platforms_by_service) != set(EXPECTED_SERVICES):
        raise AuditError("live-sbom-audit: services.json drifted from EXPECTED_SERVICES")
    return platforms_by_service


def parse_live_digests(
    yaml_text: str,
    services_json: Path = DEFAULT_SERVICES_JSON,
) -> list[dict[str, Any]]:
    """Parse and validate desired.production digests from release.yaml."""
    if not isinstance(yaml_text, str) or not yaml_text.strip():
        raise AuditError("live-sbom-audit: release.yaml is empty")
    try:
        doc = yaml.load(yaml_text, Loader=_StrictSafeLoader)
    except yaml.YAMLError as exc:
        raise AuditError("live-sbom-audit: malformed release.yaml") from exc
    if not isinstance(doc, dict):
        raise AuditError("live-sbom-audit: release.yaml root must be a mapping")
    if type(doc.get("schema")) is not int or doc["schema"] != 2:
        raise AuditError("live-sbom-audit: release.yaml schema must be integer 2")
    desired = doc.get("desired")
    if not isinstance(desired, dict):
        raise AuditError("live-sbom-audit: desired section is missing or invalid")
    generation = desired.get("generation")
    if type(generation) is not int or generation < 1:
        raise AuditError("live-sbom-audit: desired.generation must be a positive integer")
    production = desired.get("production")
    if not isinstance(production, dict):
        raise AuditError("live-sbom-audit: desired.production must be a mapping")
    missing = sorted(set(EXPECTED_SERVICES) - set(production))
    extra = sorted(set(production) - set(EXPECTED_SERVICES))
    if missing or extra:
        raise AuditError(
            "live-sbom-audit: desired.production service set mismatch "
            f"(missing={','.join(missing) or '-'}; unexpected={','.join(extra) or '-'})"
        )
    platforms_map = _load_service_platforms(services_json)
    targets: list[dict[str, Any]] = []
    for service in EXPECTED_SERVICES:
        item = production[service]
        if not isinstance(item, dict):
            raise AuditError(f"live-sbom-audit: desired.production.{service} must be a mapping")
        unknown_fields = set(item) - {"revision", "digest"}
        if unknown_fields:
            raise AuditError(
                f"live-sbom-audit: desired.production.{service} has unknown fields"
            )
        revision = item.get("revision")
        if not isinstance(revision, str) or HEX40.fullmatch(revision) is None:
            raise AuditError(
                f"live-sbom-audit: desired.production.{service}.revision must be 40 lowercase hex"
            )
        digest = item.get("digest")
        if not isinstance(digest, str) or not digest.strip():
            raise AuditError(f"live-sbom-audit: desired.production.{service}.digest is missing")
        if IMMUTABLE_DIGEST.fullmatch(digest) is None:
            raise AuditError(
                f"live-sbom-audit: desired.production.{service}.digest must be an immutable "
                "sha256:<64-hex> digest (unpinned mutable tags are forbidden)"
            )
        image = f"{REGISTRY_PREFIX}/{service}"
        targets.append(
            {
                "service": service,
                "revision": revision,
                "digest": digest,
                "generation": generation,
                "image": image,
                "image_ref": f"{image}@{digest}",
                "platforms": platforms_map[service],
            }
        )
    return targets


def _fetch_github_contents(rel_path: str, token: str, opener=None) -> bytes:
    encoded = "/".join(urllib.request.quote(part, safe="") for part in rel_path.split("/"))
    request = urllib.request.Request(
        f"{GITHUB_API_ORIGIN}/repos/{YUETO_REPO}/contents/{encoded}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    open_url = opener or urllib.request.urlopen
    try:
        with open_url(request, timeout=GITHUB_HTTP_TIMEOUT_SECONDS) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        raise AuditError(
            f"live-sbom-audit: GitHub contents read for {rel_path} returned HTTP {exc.code}"
        ) from exc
    except (OSError, TimeoutError, ValueError) as exc:
        raise AuditError(f"live-sbom-audit: failed reading {rel_path} from GitHub API") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("encoding") != "base64"
        or not isinstance(payload.get("content"), str)
        or not payload["content"].strip()
    ):
        raise AuditError(f"live-sbom-audit: malformed GitHub contents response for {rel_path}")
    try:
        return base64.b64decode(payload["content"], validate=False)
    except ValueError as exc:
        raise AuditError(f"live-sbom-audit: invalid base64 content for {rel_path}") from exc


def fetch_signed_release_ledger(
    token: str,
    *,
    policy_dir: Path = DEFAULT_POLICY_DIR,
    opener=None,
) -> str:
    if not token or not token.strip():
        raise AuditError("live-sbom-audit: GH_API_TOKEN is required for --fetch-github")
    yaml_bytes = _fetch_github_contents("release.yaml", token.strip(), opener=opener)
    sig_bytes = _fetch_github_contents("release.yaml.asc", token.strip(), opener=opener)
    verify_release_signature(yaml_bytes, sig_bytes, policy_dir=policy_dir)
    try:
        return yaml_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AuditError("live-sbom-audit: release.yaml is not valid UTF-8") from exc


def _run_external(
    argv: list[str],
    *,
    timeout: int,
    runner: Runner | None = None,
) -> subprocess.CompletedProcess[str]:
    execute = runner or subprocess.run
    try:
        return execute(
            argv,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AuditError(f"live-sbom-audit: {argv[0]} timed out") from exc
    except OSError as exc:
        raise AuditError(f"live-sbom-audit: failed to execute {argv[0]}") from exc


def download_and_verify_sbom_attestation(
    target: dict[str, Any],
    output_dir: Path,
    *,
    runner: Runner | None = None,
) -> dict[str, Path]:
    """Download CycloneDX SBOM DSSE via cosign and write verified per-arch SBOM files."""
    if runner is None and shutil.which("cosign") is None:
        raise AuditError("live-sbom-audit: cosign is not on PATH")
    verifier = _load_sibling_module("verify_sbom_attestations", "verify-sbom-attestations.py")
    proc = _run_external(
        [
            "cosign",
            "download",
            "attestation",
            f"--predicate-type={CYCLONEDX_BOM_PREDICATE}",
            target["image_ref"],
        ],
        timeout=SCAN_COMMAND_TIMEOUT_SECONDS,
        runner=runner,
    )
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        raise AuditError(
            f"live-sbom-audit: cosign download attestation failed for {target['service']}"
        )
    expected_arches = frozenset(plat.split("/", 1)[1] for plat in target["platforms"])
    try:
        verifier.verify(
            proc.stdout,
            target["image"],
            target["digest"],
            expected_arches,
            "cyclonedx",
        )
        documents = verifier._json_documents(proc.stdout)
    except ValueError as exc:
        raise AuditError(
            f"live-sbom-audit: SBOM attestation verification failed for {target['service']}: {exc}"
        ) from exc

    output_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    for doc in documents:
        statement = verifier._decode_statement(doc)
        matched = verifier._statement_platform(
            statement, target["image"], target["digest"], "cyclonedx"
        )
        if not matched:
            continue
        arch = next(iter(matched))
        dest = output_dir / f"{target['service']}-{arch}.cdx.json"
        dest.write_text(
            json.dumps(statement["predicate"], sort_keys=True) + "\n",
            encoding="utf-8",
        )
        written[arch] = dest
    if set(written) != set(expected_arches):
        raise AuditError(
            f"live-sbom-audit: incomplete extracted CycloneDX SBOM set for {target['service']}"
        )
    return written


def _osv_finding_lines(document: object, service: str) -> list[str]:
    if not isinstance(document, dict):
        raise AuditError(f"live-sbom-audit: osv-scanner output for {service} is not a JSON object")
    results = document.get("results") or []
    if not isinstance(results, list):
        raise AuditError(f"live-sbom-audit: osv-scanner results for {service} is not a list")
    lines: list[str] = []
    for entry in results:
        if not isinstance(entry, dict):
            continue
        for pkg_entry in entry.get("packages") or []:
            if not isinstance(pkg_entry, dict):
                continue
            pkg_info = pkg_entry.get("package") or {}
            pkg_name = str(pkg_info.get("name") or "unknown").strip()
            pkg_ver = str(pkg_info.get("version") or "unknown").strip()
            for vuln in pkg_entry.get("vulnerabilities") or []:
                if not isinstance(vuln, dict):
                    continue
                vuln_id = str(vuln.get("id") or "").strip()
                if vuln_id:
                    lines.append(f"{service}: {pkg_name}, {pkg_ver}, {vuln_id}")
    return sorted(set(lines))


def _filter_targets(
    targets: list[dict[str, Any]],
    *,
    service: str | None,
    platform: str | None,
) -> list[tuple[dict[str, Any], list[str]]]:
    by_name = {item["service"]: item for item in targets}
    if service is not None:
        if service not in by_name:
            raise AuditError(f"live-sbom-audit: unknown shipped service {service!r}")
        chosen = [by_name[service]]
    else:
        chosen = list(targets)
    plan: list[tuple[dict[str, Any], list[str]]] = []
    for item in chosen:
        if platform is not None:
            if platform not in item["platforms"]:
                raise AuditError(
                    f"live-sbom-audit: platform {platform!r} is not declared for {item['service']}"
                )
            plan.append((item, [platform]))
        else:
            plan.append((item, list(item["platforms"])))
    return plan


def _scan_with_trivy_image(
    target: dict[str, Any],
    platforms: list[str],
    ignorefile: Path,
    head_policy,
    runner: Runner | None,
) -> list[str]:
    if runner is None and shutil.which("trivy") is None:
        raise AuditError("live-sbom-audit: trivy is not on PATH")
    findings: list[str] = []
    with tempfile.TemporaryDirectory(prefix="yueto-live-trivy-") as tmp:
        for index, plat in enumerate(platforms):
            report_path = Path(tmp) / f"{target['service']}-{index}.json"
            argv = [
                "trivy",
                "image",
                "--platform",
                plat,
                "--severity",
                "HIGH,CRITICAL",
                "--ignore-unfixed",
                "--vuln-type",
                "os,library",
                "--scanners",
                "vuln",
                "--exit-code",
                "0",
                "--format",
                "json",
                "--timeout",
                TRIVY_TIMEOUT_FLAG,
                "--ignorefile",
                str(ignorefile),
                "--output",
                str(report_path),
                target["image_ref"],
            ]
            proc = _run_external(argv, timeout=TRIVY_TIMEOUT_SECONDS, runner=runner)
            if proc.returncode != 0:
                raise AuditError(
                    f"live-sbom-audit: trivy image failed for {target['service']} ({plat})"
                )
            if not report_path.is_file():
                raise AuditError(
                    f"live-sbom-audit: trivy report missing for {target['service']} ({plat})"
                )
            try:
                doc = json.loads(report_path.read_text(encoding="utf-8"))
                findings.extend(head_policy.finding_lines(doc, target["service"]))
            except (OSError, json.JSONDecodeError) as exc:
                raise AuditError(
                    f"live-sbom-audit: invalid trivy JSON for {target['service']} ({plat})"
                ) from exc
            except Exception as exc:
                raise AuditError(f"live-sbom-audit: {exc}") from exc
    return findings


def _scan_extracted_sboms(
    target: dict[str, Any],
    platforms: list[str],
    sboms: dict[str, Path],
    scanner: str,
    ignorefile: Path,
    head_policy,
    runner: Runner | None,
) -> list[str]:
    findings: list[str] = []
    tool = "trivy" if scanner == "trivy-sbom" else "osv-scanner"
    if runner is None and shutil.which(tool) is None:
        raise AuditError(f"live-sbom-audit: {tool} is not on PATH")
    with tempfile.TemporaryDirectory(prefix="yueto-sbom-scan-") as tmp:
        for index, plat in enumerate(platforms):
            arch = plat.split("/", 1)[1]
            sbom_path = sboms.get(arch)
            if sbom_path is None or not sbom_path.is_file():
                raise AuditError(
                    f"live-sbom-audit: missing extracted SBOM for {target['service']} ({arch})"
                )
            if scanner == "trivy-sbom":
                report_path = Path(tmp) / f"{target['service']}-{index}.json"
                argv = [
                    "trivy",
                    "sbom",
                    "--severity",
                    "HIGH,CRITICAL",
                    "--ignore-unfixed",
                    "--exit-code",
                    "0",
                    "--format",
                    "json",
                    "--timeout",
                    TRIVY_TIMEOUT_FLAG,
                    "--ignorefile",
                    str(ignorefile),
                    "--output",
                    str(report_path),
                    str(sbom_path),
                ]
                proc = _run_external(argv, timeout=TRIVY_TIMEOUT_SECONDS, runner=runner)
                if proc.returncode != 0 or not report_path.is_file():
                    raise AuditError(
                        f"live-sbom-audit: trivy sbom failed for {target['service']} ({arch})"
                    )
                try:
                    doc = json.loads(report_path.read_text(encoding="utf-8"))
                    findings.extend(head_policy.finding_lines(doc, target["service"]))
                except (OSError, json.JSONDecodeError) as exc:
                    raise AuditError(
                        f"live-sbom-audit: invalid trivy sbom JSON for {target['service']}"
                    ) from exc
                except Exception as exc:
                    raise AuditError(f"live-sbom-audit: {exc}") from exc
            else:
                argv = [
                    "osv-scanner",
                    "scan",
                    "source",
                    f"--sbom={sbom_path}",
                    "--format=json",
                ]
                proc = _run_external(argv, timeout=SCAN_COMMAND_TIMEOUT_SECONDS, runner=runner)
                if proc.returncode not in (0, 1):
                    raise AuditError(
                        f"live-sbom-audit: osv-scanner failed for {target['service']} ({arch})"
                    )
                raw_out = (proc.stdout or "").strip()
                if raw_out:
                    try:
                        doc = json.loads(raw_out)
                    except json.JSONDecodeError as exc:
                        raise AuditError(
                            f"live-sbom-audit: invalid osv-scanner JSON for {target['service']}"
                        ) from exc
                    findings.extend(_osv_finding_lines(doc, target["service"]))
                elif proc.returncode == 1:
                    raise AuditError(
                        f"live-sbom-audit: osv-scanner exited 1 with empty JSON for {target['service']}"
                    )
    return findings


def audit_targets(
    targets: list[dict[str, Any]],
    *,
    scanner: str = "trivy",
    download_attestation: bool = False,
    service: str | None = None,
    platform: str | None = None,
    ignorefile: Path = DEFAULT_TRIVY_IGNORE,
    runner: Runner | None = None,
) -> list[str]:
    """Audit selected desired.production image digests and return sorted finding lines."""
    if scanner not in {"trivy", "trivy-sbom", "osv-scanner"}:
        raise AuditError(f"live-sbom-audit: unsupported scanner {scanner!r}")
    if scanner in {"trivy", "trivy-sbom"} and not ignorefile.is_file():
        raise AuditError("live-sbom-audit: .trivyignore is missing")
    head_policy = _load_sibling_module("head_scan_policy", "head_scan_policy.py")
    selected = _filter_targets(targets, service=service, platform=platform)
    need_sbom = download_attestation or scanner in {"trivy-sbom", "osv-scanner"}
    findings: list[str] = []
    with tempfile.TemporaryDirectory(prefix="yueto-live-sbom-") as sbom_tmp:
        sbom_dir = Path(sbom_tmp)
        for target, platforms in selected:
            sboms: dict[str, Path] = {}
            if need_sbom:
                sboms = download_and_verify_sbom_attestation(
                    target, sbom_dir, runner=runner
                )
            if scanner == "trivy":
                findings.extend(
                    _scan_with_trivy_image(
                        target, platforms, ignorefile, head_policy, runner
                    )
                )
            else:
                findings.extend(
                    _scan_extracted_sboms(
                        target,
                        platforms,
                        sboms,
                        scanner,
                        ignorefile,
                        head_policy,
                        runner,
                    )
                )
    return sorted(set(findings))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--release-yaml", type=Path, help="Path to local release.yaml")
    source.add_argument(
        "--fetch-github",
        action="store_true",
        help="Fetch release.yaml and release.yaml.asc from onesyue/yueto via GH_API_TOKEN",
    )
    parser.add_argument("--release-asc", type=Path, help="Path to detached release.yaml.asc")
    parser.add_argument(
        "--no-verify-signature",
        action="store_true",
        help="Skip gpgv check on local --release-yaml fixtures only",
    )
    parser.add_argument("--policy-dir", type=Path, default=DEFAULT_POLICY_DIR)
    parser.add_argument("--services-json", type=Path, default=DEFAULT_SERVICES_JSON)
    parser.add_argument("--trivyignore", type=Path, default=DEFAULT_TRIVY_IGNORE)
    parser.add_argument(
        "--scanner",
        choices=("trivy", "trivy-sbom", "osv-scanner"),
        default="trivy",
    )
    parser.add_argument(
        "--download-attestation",
        action="store_true",
        help="Download and verify CycloneDX SBOM attestations with cosign before scanning",
    )
    parser.add_argument("--service", help="Audit one shipped service from desired.production")
    parser.add_argument("--platform", help="Audit one declared platform (e.g. linux/amd64)")
    parser.add_argument(
        "--parse-only",
        action="store_true",
        help="Verify signature and desired.production digests without running vulnerability scanners",
    )
    return parser


def _load_local_release_yaml(args: argparse.Namespace) -> str:
    yaml_path: Path = args.release_yaml
    if yaml_path.is_symlink() or not yaml_path.is_file():
        raise AuditError("live-sbom-audit: --release-yaml must be a regular file")
    try:
        yaml_bytes = yaml_path.read_bytes()
    except OSError as exc:
        raise AuditError("live-sbom-audit: cannot read --release-yaml") from exc
    if not args.no_verify_signature:
        asc_path = args.release_asc or Path(f"{yaml_path}.asc")
        if asc_path.is_symlink() or not asc_path.is_file():
            raise AuditError("live-sbom-audit: detached signature release.yaml.asc is missing")
        try:
            sig_bytes = asc_path.read_bytes()
        except OSError as exc:
            raise AuditError("live-sbom-audit: cannot read release.yaml.asc") from exc
        verify_release_signature(yaml_bytes, sig_bytes, policy_dir=args.policy_dir)
    try:
        return yaml_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AuditError("live-sbom-audit: release.yaml is not valid UTF-8") from exc


def main(argv: list[str] | None = None, *, runner: Runner | None = None, opener=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.fetch_github:
            if args.no_verify_signature:
                raise AuditError(
                    "live-sbom-audit: --no-verify-signature is forbidden with --fetch-github"
                )
            token = os.environ.get("GH_API_TOKEN", "") or os.environ.get("YUETO_CI_PAT", "")
            yaml_text = fetch_signed_release_ledger(
                token, policy_dir=args.policy_dir, opener=opener
            )
        else:
            yaml_text = _load_local_release_yaml(args)
        targets = parse_live_digests(yaml_text, services_json=args.services_json)
        if args.parse_only:
            selected = _filter_targets(targets, service=args.service, platform=args.platform)
            payload = [
                {**item, "selected_platforms": plats} for item, plats in selected
            ]
            print(json.dumps({"ok": True, "targets": payload}, sort_keys=True))
            return 0
        findings = audit_targets(
            targets,
            scanner=args.scanner,
            download_attestation=args.download_attestation,
            service=args.service,
            platform=args.platform,
            ignorefile=args.trivyignore,
            runner=runner,
        )
    except AuditError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if not findings:
        scope = args.service or "all-services"
        print(f"live desired.production digest audit ok ({scope}, scanner={args.scanner})")
        return 0

    rendered = "\n".join(findings) + "\n"
    sys.stdout.write(rendered)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as handle:
                handle.write(rendered)
        except OSError as exc:
            print(f"live-sbom-audit: step summary is not writable: {exc}", file=sys.stderr)
            return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
