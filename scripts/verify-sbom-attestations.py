#!/usr/bin/env python3
"""Verify the semantic platform set inside cosign-verified SBOM DSSE.

Cryptographic verification remains cosign's responsibility. This second gate
parses cosign's JSON-lines output and proves that the requested image digest
has a platform-specific Syft SBOM for every expected production architecture.
Counting attestations is insufficient because retries and rebuilds can append
duplicates, and an old/empty predicate must not stand in for a missing arch.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
from typing import Any
from pathlib import Path

_SCRIPTS = str(Path(__file__).resolve().parent)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
import release_pr
from source_evidence import decode_json, evidence_decoder

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import CYCLONEDX_BOM_PREDICATE, IN_TOTO_STATEMENT_V01, SPDX_DOCUMENT_PREDICATE


ALLOWED_ARCHITECTURES = frozenset({"amd64", "arm64"})
PREDICATE_TYPES = {
    "cyclonedx": CYCLONEDX_BOM_PREDICATE,
    "spdxjson": SPDX_DOCUMENT_PREDICATE,
}


def _json_documents(raw: str) -> list[Any]:
    decoder = evidence_decoder()
    documents: list[Any] = []
    offset = 0
    while True:
        while offset < len(raw) and raw[offset] in " \r\n\t":
            offset += 1
        if offset == len(raw):
            return documents
        try:
            document, offset = decoder.raw_decode(raw, offset)
        except (ValueError, RecursionError):
            raise ValueError("物料清单证明的 JSON 无效") from None
        documents.extend(document if isinstance(document, list) else [document])


def _decode_statement(document: Any) -> dict[str, Any]:
    if not isinstance(document, dict) or not isinstance(document.get("payload"), str):
        raise ValueError("cosign output document is not a DSSE object with payload")
    if document.get("payloadType", "application/vnd.in-toto+json") != "application/vnd.in-toto+json":
        raise ValueError("unexpected DSSE payload type")
    try:
        payload = base64.b64decode(document["payload"], validate=True)
        statement = decode_json(payload)
    except ValueError:
        raise ValueError("物料清单证明载荷无效") from None
    if not isinstance(statement, dict):
        raise ValueError("DSSE payload is not an in-toto statement object")
    return statement


def _statement_platform(
    statement: dict[str, Any], image: str, digest: str, sbom_format: str
) -> dict[str, str] | None:
    """Map one architecture to its manifest digest. Empty historical predicates give no coverage."""
    if statement.get("_type") != IN_TOTO_STATEMENT_V01:
        return None
    if statement.get("predicateType") != PREDICATE_TYPES[sbom_format]:
        return None

    subject = statement.get("subject")
    if not isinstance(subject, list) or len(subject) != 1:
        return None
    expected_hex = digest.removeprefix("sha256:")
    if subject[0] != {"name": image, "digest": {"sha256": expected_hex}}:
        return None

    predicate = statement.get("predicate")
    if not isinstance(predicate, dict):
        return None
    if sbom_format == "cyclonedx":
        return _cyclonedx_platform(predicate, image, digest)
    return _spdx_platform(predicate, digest)


def _cyclonedx_platform(predicate: dict, image: str, digest: str) -> dict[str, str] | None:
    if predicate.get("bomFormat") != "CycloneDX":
        return None
    if not isinstance(predicate.get("specVersion"), str) or not predicate["specVersion"].strip():
        return None
    metadata = predicate.get("metadata")
    component = metadata.get("component") if isinstance(metadata, dict) else None
    if not isinstance(component, dict):
        return None
    platform_digest = component.get("version")
    if (
        component.get("type") != "container"
        or component.get("name") != image
        or not isinstance(platform_digest, str)
        or re.fullmatch(r"sha256:[0-9a-f]{64}", platform_digest) is None
    ):
        return None
    properties = component.get("properties")
    if not isinstance(properties, list):
        return {}
    subject_digests, architectures = [], []
    for prop in properties:
        if not isinstance(prop, dict) or not isinstance(prop.get("value"), str):
            return {}
        if prop.get("name") == "onesyue:sbom:subject:digest":
            subject_digests.append(prop["value"])
        if prop.get("name") == "onesyue:sbom:platform:architecture":
            architectures.append(prop["value"])
    if subject_digests != [digest] or len(architectures) != 1 or architectures[0] not in ALLOWED_ARCHITECTURES:
        return {}
    return {architectures[0]: platform_digest}


def _spdx_platform(predicate: dict, digest: str) -> dict[str, str] | None:
    if (
        not isinstance(predicate.get("spdxVersion"), str)
        or not predicate["spdxVersion"].startswith("SPDX-")
        or not predicate["spdxVersion"][5:].strip()
        or predicate.get("SPDXID") != "SPDXRef-DOCUMENT"
        or predicate.get("dataLicense") != "CC0-1.0"
        or not isinstance(predicate.get("name"), str)
        or not predicate["name"].strip()
        or not isinstance(predicate.get("packages"), list)
        or not isinstance(predicate.get("documentNamespace"), str)
        or not predicate["documentNamespace"].strip()
    ):
        return None
    comment = predicate.get("documentComment")
    if not isinstance(comment, str):
        return {}
    markers: dict[str, str] = {}
    for line in comment.splitlines():
        if not line.startswith("onesyue:sbom:"):
            continue
        key, separator, value = line.partition("=")
        if not separator or key in markers:
            return {}
        markers[key] = value
    if markers.get("onesyue:sbom:subject:digest") != digest:
        return {}
    platform_digest = markers.get("onesyue:sbom:platform:digest", "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", platform_digest):
        return {}
    architecture = markers.get("onesyue:sbom:platform:architecture", "")
    if architecture not in ALLOWED_ARCHITECTURES:
        return {}
    return {architecture: platform_digest}


def _bind_platform(manifests: dict[str, str], platform: dict[str, str]) -> None:
    (arch, manifest), = platform.items()
    if manifests.setdefault(arch, manifest) != manifest:
        raise ValueError(f"{arch} 平台镜像摘要不一致")
    if len(set(manifests.values())) != len(manifests):
        raise ValueError("不同架构使用了同一平台镜像摘要")


def verify(
    raw: str,
    image: str,
    digest: str,
    expected: frozenset[str],
    sbom_format: str = "cyclonedx",
) -> tuple[dict[str, str], int, int]:
    if not re.fullmatch(r"ghcr\.io/onesyue/[a-z0-9][a-z0-9._-]*", image):
        raise ValueError("image must be an exact onesyue GHCR repository")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("digest must be canonical sha256:<64 lowercase hex>")
    if not expected or not expected <= ALLOWED_ARCHITECTURES:
        raise ValueError("expected architectures must be amd64 and/or arm64")

    if sbom_format not in PREDICATE_TYPES:
        raise ValueError("SBOM format must be cyclonedx or spdxjson")
    documents = _json_documents(raw)
    if not documents:
        raise ValueError("cosign returned no attestation documents")
    manifests: dict[str, str] = {}
    matched = 0
    for document in documents:
        platform = _statement_platform(
            _decode_statement(document), image, digest, sbom_format
        )
        if not platform:
            continue
        _bind_platform(manifests, platform)
        matched += 1

    observed = set(manifests)
    missing = sorted(expected - observed)
    unexpected = sorted(observed - expected)
    if missing or unexpected:
        raise ValueError(
            f"verified {sbom_format} set does not equal the expected platforms"
            f" (missing={','.join(missing) or '-'};"
            f" unexpected={','.join(unexpected) or '-'})"
        )
    return manifests, matched, len(documents)


def diagnose_bundle(bundle: Any) -> None:
    """Check a synthetic v1 bundle offline. This never authenticates a signature.

    receipt is a promoted receipt, provenance is an array of verification results,
    and sbom maps both format names to arrays of base64 DSSE payload envelopes.
    Each document in this snapshot must agree, including repeated attestations.
    """
    if (not isinstance(bundle, dict) or set(bundle) != {"schema", "receipt", "provenance", "sbom"}
            or type(bundle["schema"]) is not int or bundle["schema"] != 1):
        raise ValueError("证据包字段或版本无效")
    try:
        receipt = release_pr.build_receipt(bundle["receipt"])
    except release_pr.ReleasePrError:
        raise ValueError("发布回执无效") from None
    try:
        release_pr.check_provenance(bundle["provenance"], receipt)
    except release_pr.ReleasePrError:
        raise ValueError("构建来源无效或与发布回执不一致") from None

    sbom = bundle["sbom"]
    if not isinstance(sbom, dict) or set(sbom) != set(PREDICATE_TYPES):
        raise ValueError("物料清单必须包含 CycloneDX 和 SPDX")
    expected = set(receipt["architectures"].split(","))
    manifests: dict[str, str] = {}
    for format_name in PREDICATE_TYPES:
        documents = sbom[format_name]
        if not isinstance(documents, list) or not documents:
            raise ValueError(f"{format_name} 证明列表无效")
        observed = set()
        for index, document in enumerate(documents, 1):
            try:
                statement = _decode_statement(document)
            except ValueError:
                raise ValueError(f"{format_name} 第 {index} 份证明载荷无效") from None
            platform = _statement_platform(statement, receipt["image"], receipt["digest"], format_name)
            if not platform:
                raise ValueError(f"{format_name} 第 {index} 份证明无效或与回执不一致")
            _bind_platform(manifests, platform)
            observed.update(platform)
        if observed != expected:
            raise ValueError(f"{format_name} 架构集合与发布回执不一致")


def _diagnose_file(args: list[str]) -> None:
    if len(args) != 1 or not args[0].strip() or "\0" in args[0]:
        raise ValueError("请提供一个证据包文件路径")
    try:
        path = Path(args[0])
        if not path.is_file():
            raise ValueError
        bundle = decode_json(path.read_bytes())
    except (OSError, ValueError):
        raise ValueError("无法读取证据包或 JSON 无效") from None
    try:
        diagnose_bundle(bundle)
    except ValueError as exc:
        raise ValueError(f"证据包诊断失败：{exc}") from None


def _verify_stream(args: argparse.Namespace) -> None:
    parts = [arch.strip() for arch in args.expected_architectures.split(",")]
    expected = frozenset(parts)
    if len(parts) != len(expected):
        raise ValueError("duplicate expected architecture")
    try:
        raw = sys.stdin.buffer.read().decode("utf-8") if hasattr(sys.stdin, "buffer") else sys.stdin.read()
    except (OSError, ValueError):
        raise ValueError("cannot read attestation input") from None
    manifests, matched, total = verify(raw, args.image, args.digest, expected, args.format)
    if args.print_manifests:
        print(json.dumps(manifests, sort_keys=True))
    elif not args.json:
        print(f"verified {args.format} architectures: "
              f"{','.join(sorted(expected))} ({matched}/{total} matching statements)")


def main() -> int:
    argv = sys.argv[1:]
    diagnostics = "--json" in argv
    bundle = argv[:1] == ["diagnose-bundle"]
    check = "bundle" if bundle else "sbom"
    parser = argparse.ArgumentParser(
        allow_abbrev=False, add_help=not diagnostics, exit_on_error=not diagnostics,
        epilog="离线诊断：diagnose-bundle <证据包.json> [--json]，仅检查一致性，不验证签名。",
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="输出一条脱敏的一致性检查结果")
    output.add_argument("--print-manifests", action="store_true", help="输出各架构的镜像摘要以核对两种格式")
    parser.add_argument("--image", required=True)
    parser.add_argument("--digest", required=True)
    parser.add_argument("--expected-architectures", required=True)
    parser.add_argument(
        "--format",
        choices=tuple(PREDICATE_TYPES),
        default="cyclonedx",
    )
    try:
        if bundle:
            _diagnose_file([arg for arg in argv[1:] if arg != "--json"])
            if not diagnostics:
                print("离线证据包一致性检查通过，未验证签名")
        else:
            _verify_stream(parser.parse_args(argv))
    except argparse.ArgumentError:
        return release_pr.verification_report(check, 2, "invalid arguments")
    except ValueError as exc:
        if diagnostics:
            return release_pr.verification_report(check, 1, str(exc))
        print(str(exc) if bundle else f"SBOM attestation policy rejected input: {exc}", file=sys.stderr)
        return 1
    return release_pr.verification_report(check, 0) if diagnostics else 0


if __name__ == "__main__":
    raise SystemExit(main())
