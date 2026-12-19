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
    decoder = json.JSONDecoder()
    documents: list[Any] = []
    offset = 0
    while True:
        while offset < len(raw) and raw[offset].isspace():
            offset += 1
        if offset == len(raw):
            return documents
        document, offset = decoder.raw_decode(raw, offset)
        documents.extend(document if isinstance(document, list) else [document])


def _decode_statement(document: Any) -> dict[str, Any]:
    if not isinstance(document, dict) or not isinstance(document.get("payload"), str):
        raise ValueError("cosign output document is not a DSSE object with payload")
    payload = base64.b64decode(document["payload"], validate=True)
    statement = json.loads(payload)
    if not isinstance(statement, dict):
        raise ValueError("DSSE payload is not an in-toto statement object")
    return statement


def _statement_architectures(
    statement: dict[str, Any], image: str, digest: str, sbom_format: str
) -> frozenset[str] | None:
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
            return frozenset()
        subject_digests: set[str] = set()
        architectures: set[str] = set()
        for prop in properties:
            if not isinstance(prop, dict):
                return frozenset()
            value = prop.get("value")
            if prop.get("name") == "onesyue:sbom:subject:digest":
                if not isinstance(value, str):
                    return frozenset()
                subject_digests.add(value)
            elif prop.get("name") == "onesyue:sbom:platform:architecture":
                if not isinstance(value, str) or value not in ALLOWED_ARCHITECTURES:
                    return frozenset()
                architectures.add(value)
        if subject_digests != {digest}:
            return frozenset()
        return frozenset(architectures)

    if (
        not isinstance(predicate.get("spdxVersion"), str)
        or not predicate["spdxVersion"].startswith("SPDX-")
        or predicate.get("SPDXID") != "SPDXRef-DOCUMENT"
        or predicate.get("dataLicense") != "CC0-1.0"
        or not isinstance(predicate.get("documentNamespace"), str)
        or not predicate["documentNamespace"].strip()
    ):
        return None
    comment = predicate.get("documentComment")
    if not isinstance(comment, str):
        return frozenset()
    markers: dict[str, set[str]] = {}
    for line in comment.splitlines():
        if not line.startswith("onesyue:sbom:") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        markers.setdefault(key, set()).add(value)
    if markers.get("onesyue:sbom:subject:digest") != {digest}:
        return frozenset()
    platform_digests = markers.get("onesyue:sbom:platform:digest", set())
    if len(platform_digests) != 1 or re.fullmatch(
        r"sha256:[0-9a-f]{64}", next(iter(platform_digests))
    ) is None:
        return frozenset()
    architectures = markers.get("onesyue:sbom:platform:architecture", set())
    return frozenset(architectures) if architectures <= ALLOWED_ARCHITECTURES else frozenset()


def verify(
    raw: str,
    image: str,
    digest: str,
    expected: frozenset[str],
    sbom_format: str = "cyclonedx",
    *,
    diagnostic: dict | None = None,
) -> None:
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
    observed: set[str] = set()
    matched = 0
    verified = 0
    for document in documents:
        architectures = _statement_architectures(
            _decode_statement(document), image, digest, sbom_format
        )
        if architectures is None:
            continue
        matched += 1
        # A platform scan must describe one native architecture. A combined
        # or empty predicate cannot satisfy either platform requirement.
        if len(architectures) == 1:
            observed.update(architectures)
            verified += 1

    missing = sorted(expected - observed)
    unexpected = sorted(observed - expected)
    if diagnostic is not None:
        diagnostic.update(
            format=sbom_format, total_attestations=len(documents),
            matching_statements=matched, verified_attestations=verified,
            architectures=sorted(observed), missing=missing, unexpected=unexpected,
        )
    if missing or unexpected:
        raise ValueError(
            f"verified {sbom_format} set does not equal the expected platforms"
            f" (missing={','.join(missing) or '-'};"
            f" unexpected={','.join(unexpected) or '-'})"
        )
    if diagnostic is None:
        print(
            f"verified {sbom_format} architectures: "
            f"{','.join(sorted(expected))} ({matched}/{len(documents)} matching statements)"
        )


class Parser(argparse.ArgumentParser):
    def error(self, message):
        if "--json" in sys.argv[1:]:
            print(json.dumps({"ok": False, "error": "命令行参数无效"}, ensure_ascii=False))
            self.exit(2)
        super().error(message)


def main() -> int:
    parser = Parser()
    parser.add_argument("--json", action="store_true", help="以 JSON 输出证明验证结果")
    parser.add_argument("--image", required=True)
    parser.add_argument("--digest", required=True)
    parser.add_argument("--expected-architectures", required=True)
    parser.add_argument(
        "--format",
        choices=tuple(PREDICATE_TYPES),
        default="cyclonedx",
    )
    args = parser.parse_args()
    expected = frozenset(
        architecture.strip()
        for architecture in args.expected_architectures.split(",")
        if architecture.strip()
    )
    diagnostic = {} if args.json else None
    try:
        verify(sys.stdin.read(), args.image, args.digest, expected, args.format, diagnostic=diagnostic)
    except (ValueError, RecursionError, OSError) as exc:
        if diagnostic is not None:
            error = "证明架构与预期不符" if diagnostic else "软件物料清单证明无效"
            print(json.dumps({"ok": False, "error": error, **diagnostic}, ensure_ascii=False))
        else:
            print(f"SBOM attestation policy rejected input: {exc}", file=sys.stderr)
        return 1
    if diagnostic is not None:
        print(json.dumps({"ok": True, **diagnostic}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
