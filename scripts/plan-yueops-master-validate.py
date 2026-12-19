#!/usr/bin/env python3
"""Resolve official validation-only inputs for yueops origin/master.

Private yueops has no hosted Actions, so native+ordinary validate used to run
only at ship time. This planner feeds the existing ``build.yml``
``validation_only`` path: the current yueops default-branch SHA, the desired
``yueops-web`` revision from ``onesyue/yueto`` ``release/yueops-web.yaml``
(falling back to ``release.yaml``, then GHCR ``promoted-*`` only if the ledger
cannot be read) so ``migration_base`` matches ``ship.sh`` 100%, and the
reviewed Board contract pin.

    GH_API_TOKEN=... python3 scripts/plan-yueops-master-validate.py

Prints one JSON object with ``source``, ``migration_base`` and
``board_revision`` (each a 40-hex SHA). Fail closed: an enumeration problem
must never look like "nothing to validate".
"""

from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import GITHUB_API_ORIGIN, GITHUB_HTTP_TIMEOUT_SECONDS

SCRIPTS = Path(__file__).resolve().parent
OWNER = "onesyue"
YUEOPS_REPO = f"{OWNER}/yueops"
YUETO_REPO = f"{OWNER}/yueto"
PROMOTED_SERVICE = "yueops-web"
RELEASE_LEDGER_PATHS = (f"release/{PROMOTED_SERVICE}.yaml", "release.yaml")
SHA = re.compile(r"^[0-9a-f]{40}$")
PROMOTED_TAG = re.compile(r"^promoted-([0-9a-f]{40})-([0-9a-f]{64})$")


class PlanError(Exception):
    pass


def load_sibling(name: str):
    path = SCRIPTS / name
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        raise PlanError(f"cannot load {name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def request_json(url: str, token: str) -> object:
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=GITHUB_HTTP_TIMEOUT_SECONDS) as response:  # noqa: S310
            return json.load(response)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise PlanError(f"cannot read {url.split('?', 1)[0]}: {exc}") from exc


def parse_desired_revision(yaml_text: str, service: str = PROMOTED_SERVICE) -> str | None:
    """Extract desired.production.<service>.revision (or flat desired.revision) without third-party deps."""
    in_desired = False
    desired_indent = -1
    in_production = False
    production_indent = -1
    in_service = False
    service_indent = -1
    for raw_line in yaml_text.splitlines():
        stripped = raw_line.split("#", 1)[0].rstrip()
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        token = stripped.strip()
        if in_desired and indent <= desired_indent:
            in_desired = in_production = in_service = False
        if in_production and indent <= production_indent:
            in_production = in_service = False
        if in_service and indent <= service_indent:
            in_service = False
        if indent == 0 and token == "desired:":
            in_desired = True
            desired_indent = indent
            continue
        if not in_desired:
            continue
        if not in_production and token == "production:":
            in_production = True
            production_indent = indent
            continue
        if in_production and not in_service and token == f"{service}:":
            in_service = True
            service_indent = indent
            continue
        if (in_service or not in_production) and token.startswith("revision:"):
            value = token.split(":", 1)[1].strip().strip("\"'")
            if not SHA.fullmatch(value):
                raise PlanError(f"malformed desired revision for {service}: {value!r}")
            return value
    return None


def resolve_desired_revision(token: str, *, service: str = PROMOTED_SERVICE) -> str | None:
    """Read desired revision from onesyue/yueto release/<service>.yaml or release.yaml."""
    last_error: PlanError | None = None
    for rel_path in RELEASE_LEDGER_PATHS:
        encoded_path = "/".join(urllib.request.quote(part, safe="") for part in rel_path.split("/"))
        try:
            payload = request_json(
                f"{GITHUB_API_ORIGIN}/repos/{YUETO_REPO}/contents/{encoded_path}",
                token,
            )
        except PlanError as exc:
            last_error = exc
            continue
        if not isinstance(payload, dict) or payload.get("encoding") != "base64":
            continue
        raw_b64 = payload.get("content")
        if not isinstance(raw_b64, str) or not raw_b64.strip():
            continue
        try:
            decoded = base64.b64decode(raw_b64).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise PlanError(f"cannot decode {rel_path}: {exc}") from exc
        revision = parse_desired_revision(decoded, service=service)
        if revision is not None:
            return revision
    if last_error is not None:
        raise last_error
    return None


def resolve_source_sha(token: str, *, ref: str = "master") -> str:
    if SHA.fullmatch(ref):
        return ref
    encoded = urllib.request.quote(ref, safe="")
    payload = request_json(
        f"{GITHUB_API_ORIGIN}/repos/{YUEOPS_REPO}/commits/{encoded}",
        token,
    )
    if not isinstance(payload, dict):
        raise PlanError("yueops default-branch commit payload is malformed")
    sha = payload.get("sha")
    if not isinstance(sha, str) or SHA.fullmatch(sha) is None:
        raise PlanError("yueops default-branch SHA is missing or malformed")
    return sha


def newest_promoted_revision(versions: list[dict]) -> str:
    newest: tuple[str, str] | None = None
    for version in versions:
        tags = (((version.get("metadata") or {}).get("container") or {}).get("tags")) or []
        if not isinstance(tags, list):
            raise PlanError(f"{PROMOTED_SERVICE}: malformed package version tags")
        updated = version.get("updated_at")
        for tag in tags:
            if not isinstance(tag, str) or not tag.startswith("promoted-"):
                continue
            match = PROMOTED_TAG.match(tag)
            if not match:
                raise PlanError(f"{PROMOTED_SERVICE}: malformed promotion marker {tag!r}")
            if not isinstance(updated, str) or not updated:
                raise PlanError(f"{PROMOTED_SERVICE}: promoted version without updated_at")
            if newest is None or updated > newest[0]:
                newest = (updated, match.group(1))
    if newest is None:
        raise PlanError(f"{PROMOTED_SERVICE}: no promoted-* marker in package versions")
    return newest[1]


def resolve_board_revision() -> str:
    contract = load_sibling("validate-native-node-contract.py")
    try:
        revision = contract.resolve_yueboard_contract_ref("")
    except ValueError as exc:
        raise PlanError(f"cannot resolve the promoted Board revision: {exc}") from exc
    if not isinstance(revision, str) or SHA.fullmatch(revision) is None:
        raise PlanError("reviewed Board contract pin is missing or malformed")
    return revision


def plan(
    *,
    token: str,
    ref: str,
    source_token: str | None = None,
    versions_for=None,
    desired_for=None,
) -> dict[str, str]:
    package_token = token
    commit_token = source_token or token
    if not package_token:
        raise PlanError("GH_API_TOKEN is required to resolve the promoted baseline")
    if not commit_token:
        raise PlanError("GH_SOURCE_TOKEN is required to resolve yueops master")
    explicit_versions = versions_for is not None
    if versions_for is None:
        rescan = load_sibling("plan-rescan-targets.py")

        def versions_for(service: str) -> list[dict]:
            return rescan.fetch_versions(service, satisfied=rescan.has_promoted_marker)

    if desired_for is None and not explicit_versions:
        desired_for = resolve_desired_revision

    source = resolve_source_sha(commit_token, ref=ref)
    migration_base: str | None = None
    if desired_for is not None:
        try:
            migration_base = desired_for(commit_token)
        except PlanError:
            migration_base = None
    if migration_base is None:
        try:
            versions = versions_for(PROMOTED_SERVICE)
        except Exception as exc:  # the rescan planner raises its own PlanError type
            if type(exc).__name__ == "PlanError":
                raise PlanError(str(exc)) from exc
            raise
        migration_base = newest_promoted_revision(versions)
    return {
        "source": source,
        "migration_base": migration_base,
        "board_revision": resolve_board_revision(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 YueOps 主分支验证计划", exit_on_error=False)
    parser.add_argument("--json", action="store_true", help="输出结构化验证计划诊断")
    try:
        args = parser.parse_args(argv)
    except argparse.ArgumentError:
        print(json.dumps({"error": "命令参数无效"}, ensure_ascii=False), file=sys.stderr)
        return 2
    token = os.environ.get("GH_API_TOKEN", "")
    source_token = os.environ.get("GH_SOURCE_TOKEN", "") or token
    ref = os.environ.get("YUEOPS_VALIDATE_REF", "master").strip() or "master"
    try:
        payload = plan(token=token, ref=ref, source_token=source_token)
    except (PlanError, ValueError, OSError) as exc:
        if args.json:
            print(json.dumps({"error": "无法解析验证计划，请检查访问权限和版本信息"}, ensure_ascii=False), file=sys.stderr)
        elif isinstance(exc, PlanError):
            print(f"::error::{exc}", file=sys.stderr)
        else:
            raise
        return 2
    print(json.dumps({"validation_plan": payload} if args.json else payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
