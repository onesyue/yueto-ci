#!/usr/bin/env python3
"""Record promoted image identities and verify their provenance."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

_SCRIPTS = str(Path(__file__).resolve().parent)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
from source_evidence import decode_json

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import (
    ACTIONS_OIDC_ISSUER,
    GITHUB_HTTPS_ORIGIN,
    SLSA_PROVENANCE_PREDICATE,
)


WORKFLOW_IDENTITY = (
    f"{GITHUB_HTTPS_ORIGIN}/onesyue/yueto-ci/.github/workflows/build.yml@refs/heads/master"
)
OIDC_ISSUER = ACTIONS_OIDC_ISSUER
PROVENANCE_PREDICATE = SLSA_PROVENANCE_PREDICATE
SIGNER_WORKFLOW = "github.com/onesyue/yueto-ci/.github/workflows/build.yml"
CI_REPO = "onesyue/yueto-ci"
REGISTRY = "ghcr.io/onesyue"
ARCHITECTURES = frozenset({"amd64", "arm64"})

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", re.ASCII)
RUN_RE = re.compile(r"^[1-9][0-9]{0,19}$")
SERVICE_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
INVOCATION_RE = re.compile(
    rf"^{re.escape(GITHUB_HTTPS_ORIGIN)}/{re.escape(CI_REPO)}/actions/runs/([1-9][0-9]*)/attempts/([1-9][0-9]*)$"
)
RECEIPT_FIELDS = (
    "service", "revision", "digest", "image", "architectures",
    "run_id", "run_attempt", "workflow_sha", "promoted_at",
)

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "services.json"


class ReleasePrError(ValueError):
    """The promotion receipt or its provenance is invalid."""


def _file_path(value: str | Path) -> Path:
    if not isinstance(value, (str, Path)) or not str(value).strip() or "\0" in str(value):
        raise ReleasePrError("文件路径无效")
    return Path(value)


def _read_json(path: str | Path, error: str):
    source = _file_path(path)
    try:
        if not source.is_file():
            raise ReleasePrError(error)
        return decode_json(source.read_bytes())
    except (OSError, ValueError):
        raise ReleasePrError(error) from None


def load_catalog() -> dict[str, dict]:
    payload = _read_json(CATALOG_PATH, "services catalog is unreadable")
    if not isinstance(payload, list):
        raise ReleasePrError("services catalog is not a list")
    catalog: dict[str, dict] = {}
    for item in payload:
        if (not isinstance(item, dict) or not isinstance(item.get("service"), str)
                or not SERVICE_RE.fullmatch(item["service"])):
            raise ReleasePrError("services catalog entry is missing a service name")
        if item["service"] in catalog:
            raise ReleasePrError("服务目录中存在重复服务")
        catalog[item["service"]] = item
    return catalog


def require_service(service: str) -> dict:
    if not isinstance(service, str) or not SERVICE_RE.fullmatch(service):
        raise ReleasePrError("service name is not a path token")
    catalog = load_catalog()
    item = catalog.get(service)
    if item is None:
        raise ReleasePrError("unknown service")
    return item


def cosign_identity_args() -> list[str]:
    return [
        "--certificate-identity", WORKFLOW_IDENTITY,
        "--certificate-oidc-issuer", OIDC_ISSUER,
    ]


def attestation_argv(image: str, digest: str) -> list[str]:
    if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        raise ReleasePrError("digest is not sha256:<64-hex>")
    if not isinstance(image, str) or not re.fullmatch(rf"{re.escape(REGISTRY)}(?:/[a-z0-9][a-z0-9._-]*)+", image):
        raise ReleasePrError("image is not a registry repository name")
    return [
        "gh", "attestation", "verify", f"oci://{image}@{digest}",
        "--repo", CI_REPO,
        "--bundle-from-oci",
        "--signer-workflow", SIGNER_WORKFLOW,
        "--cert-oidc-issuer", OIDC_ISSUER,
        "--predicate-type", PROVENANCE_PREDICATE,
        "--format", "json",
    ]


def _architectures(value: str) -> str:
    parts = [item.strip() for item in value.split(",")]
    if not parts or any(item == "" for item in parts):
        raise ReleasePrError("architectures are empty")
    if len(parts) != len(set(parts)) or any(item not in ARCHITECTURES for item in parts):
        raise ReleasePrError("architectures must be amd64 and arm64 only")
    return ",".join(parts)


def build_receipt(fields: dict[str, str]) -> dict[str, str]:
    if not isinstance(fields, dict) or set(fields) != set(RECEIPT_FIELDS):
        raise ReleasePrError("promoted receipt fields differ")
    if any(not isinstance(value, str) or not value.strip() for value in fields.values()):
        raise ReleasePrError("发布回执字段必须是非空字符串")
    service = fields["service"]
    require_service(service)
    revision = fields["revision"]
    digest = fields["digest"]
    image = fields["image"]
    workflow_sha = fields["workflow_sha"]
    promoted_at = fields["promoted_at"]
    run_id = fields["run_id"]
    run_attempt = fields["run_attempt"]
    if not SHA_RE.fullmatch(revision) or not SHA_RE.fullmatch(workflow_sha):
        raise ReleasePrError("revision or workflow sha is not 40 hex characters")
    if not DIGEST_RE.fullmatch(digest):
        raise ReleasePrError("digest is not sha256:<64-hex>")
    if image != f"{REGISTRY}/{service}":
        raise ReleasePrError("image does not match the service repository")
    if not TS_RE.fullmatch(promoted_at):
        raise ReleasePrError("promoted_at is not UTC second-resolution")
    try:
        datetime.strptime(promoted_at, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        raise ReleasePrError("发布时间无效") from None
    if not RUN_RE.fullmatch(run_id) or not RUN_RE.fullmatch(run_attempt):
        raise ReleasePrError("run id or attempt is not a positive integer")
    return {
        "architectures": _architectures(fields["architectures"]),
        "digest": digest,
        "image": image,
        "promoted_at": promoted_at,
        "revision": revision,
        "run_attempt": run_attempt,
        "run_id": run_id,
        "service": service,
        "workflow_sha": workflow_sha,
    }


def load_receipt(path: str | Path) -> dict[str, str]:
    return build_receipt(_read_json(path, "promoted receipt is unreadable"))


def check_provenance(results, receipt: dict[str, str]) -> None:
    if not isinstance(results, list) or not results:
        raise ReleasePrError("provenance results are missing")
    receipt = build_receipt(receipt)
    subject = {"name": receipt["image"], "digest": {"sha256": receipt["digest"][7:]}}
    for item in results:
        if not isinstance(item, dict):
            raise ReleasePrError("provenance result is not an object")
        verified = item.get("verificationResult")
        if not isinstance(verified, dict):
            raise ReleasePrError("provenance verification result is missing")
        signature = verified.get("signature")
        statement = verified.get("statement")
        if not isinstance(signature, dict) or not isinstance(statement, dict):
            raise ReleasePrError("provenance statement is missing")
        certificate = signature.get("certificate")
        if not isinstance(certificate, dict):
            raise ReleasePrError("provenance certificate is missing")
        if certificate.get("buildSignerURI") != WORKFLOW_IDENTITY:
            raise ReleasePrError("provenance signer is not this workflow on master")
        if certificate.get("sourceRepositoryRef") != "refs/heads/master":
            raise ReleasePrError("provenance source ref is not master")
        if statement.get("predicateType") != PROVENANCE_PREDICATE:
            raise ReleasePrError("provenance predicate type differs")
        if statement.get("subject") != [subject]:
            raise ReleasePrError("provenance subject image or digest differs")
        uri = certificate.get("runInvocationURI")
        invocation = INVOCATION_RE.fullmatch(uri) if isinstance(uri, str) else None
        if invocation is None:
            raise ReleasePrError("provenance certificate has no run identity")
        if (invocation.groups() != (receipt["run_id"], receipt["run_attempt"])
                or certificate.get("buildSignerDigest") != receipt["workflow_sha"]):
            raise ReleasePrError("provenance does not name this build")


def cmd_record(args: argparse.Namespace) -> int:
    receipt = build_receipt({
        "service": args.service,
        "revision": args.revision,
        "digest": args.digest,
        "image": args.image,
        "architectures": args.architectures,
        "run_id": args.run_id,
        "run_attempt": args.run_attempt,
        "workflow_sha": args.workflow_sha,
        "promoted_at": args.promoted_at,
    })
    destination = _file_path(args.output)
    try:
        destination.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except (OSError, ValueError):
        raise ReleasePrError("无法写入发布回执") from None
    return 0


def cmd_field(args: argparse.Namespace) -> int:
    receipt = load_receipt(args.receipt)
    if args.key not in receipt:
        raise ReleasePrError("unknown receipt field")
    print(receipt[args.key])
    return 0


def cmd_print(args: argparse.Namespace) -> int:
    if args.item == "identity":
        print(WORKFLOW_IDENTITY)
    elif args.item == "issuer":
        print(OIDC_ISSUER)
    else:
        raise ReleasePrError("unknown print item")
    return 0


def cmd_cosign_identity(_: argparse.Namespace) -> int:
    for arg in cosign_identity_args():
        print(arg)
    return 0


def cmd_attestation(args: argparse.Namespace) -> int:
    for arg in attestation_argv(args.image, args.digest):
        print(arg)
    return 0


def cmd_check_provenance(args: argparse.Namespace) -> int:
    receipt = load_receipt(args.receipt)
    results = _read_json(args.attestation, "attestation file is unreadable")
    check_provenance(results, receipt)
    return 0


def verification_report(check: str, code: int, error: str | None = None) -> int:
    """Only pass policy messages here, never input, paths or parser exceptions."""
    print(json.dumps({
        "schema": 1, "check": check, "exit_code": code,
        "status": ("consistent", "rejected", "error")[code],
        "error": error, "release_acceptance": False, "signature_verified": False,
    }, sort_keys=True))
    return code


def build_parser(*, diagnostics: bool = False) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="release_pr", exit_on_error=not diagnostics)
    sub = parser.add_subparsers(dest="command", required=True)

    record = sub.add_parser("record-promoted")
    for name in RECEIPT_FIELDS:
        record.add_argument("--" + name.replace("_", "-"), dest=name, required=True)
    record.add_argument("--output", required=True)
    record.set_defaults(func=cmd_record)

    field = sub.add_parser("field")
    field.add_argument("receipt")
    field.add_argument("key")
    field.set_defaults(func=cmd_field)

    printer = sub.add_parser("print")
    printer.add_argument("item", choices=("identity", "issuer"))
    printer.set_defaults(func=cmd_print)

    identity = sub.add_parser("cosign-identity-args")
    identity.set_defaults(func=cmd_cosign_identity)

    attestation = sub.add_parser("attestation-args")
    attestation.add_argument("--image", required=True)
    attestation.add_argument("--digest", required=True)
    attestation.set_defaults(func=cmd_attestation)

    check = sub.add_parser("check-provenance", add_help=not diagnostics,
                           allow_abbrev=False, exit_on_error=not diagnostics)
    check.add_argument("--receipt", required=True)
    check.add_argument("--attestation", required=True)
    check.add_argument("--json", action="store_true", help="输出一条脱敏的一致性检查结果")
    check.set_defaults(func=cmd_check_provenance)

    return parser


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    diagnostics = argv[:1] == ["check-provenance"] and "--json" in argv
    try:
        args = build_parser(diagnostics=diagnostics).parse_args(argv)
        result = args.func(args)
    except argparse.ArgumentError:
        return verification_report("provenance", 2, "invalid arguments")
    except ReleasePrError as exc:
        if diagnostics:
            return verification_report("provenance", 1, str(exc))
        print(f"release-pr: {exc}", file=sys.stderr)
        return 1
    return verification_report("provenance", result) if diagnostics else result


if __name__ == "__main__":
    raise SystemExit(main())
