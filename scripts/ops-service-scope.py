#!/usr/bin/env python3
"""Per-service YueOps build scope, owned pytest selection, and promotion verdicts.

Group builds include the logical path owners and every image whose native
build inputs cannot be proved unchanged between the specified Git revisions.
"""

from __future__ import annotations

import argparse
import json
import re
import runpy
import subprocess
import sys
from pathlib import Path

OPS_VALIDATION = "yueops"
SCHEMA = 1
REQUIRED_MANIFEST_KEYS = {
    "schema",
    "services",
    "owned",
    "shared",
    "non_runtime_prefixes",
    "host_and_validation_files",
    "tests",
}
MANIFEST_KEYS = REQUIRED_MANIFEST_KEYS | {"shared_groups", "host_and_validation_prefixes"}
MODULE_RE = re.compile(r"tests/(?:[A-Za-z0-9_.-]+/)*test_[A-Za-z0-9_.-]+\.py")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
HEX = set("0123456789abcdef")


class ScopeError(Exception):
    """The scope document, plan, or verdict cannot be trusted."""


class PromotionRefused(ScopeError):
    """This image has no passed owned-selection verdict."""


def manifest_path() -> Path:
    return Path(__file__).resolve().parents[1] / "ops-service-scope.json"


def services_catalog_path() -> Path:
    return Path(__file__).resolve().parents[1] / "services.json"


def _prefix_overlap(left: str, right: str) -> bool:
    return left.startswith(right) or right.startswith(left)


def _check_prefix(prefix: str) -> None:
    if not isinstance(prefix, str) or prefix.strip() != prefix or prefix == "":
        raise ScopeError(f"bad prefix {prefix!r}")
    if ".." in prefix.split("/"):
        raise ScopeError(f"bad prefix {prefix!r}")


def _check_service_catalog(services: object, catalog: object) -> None:
    if (
        not isinstance(services, list)
        or not services
        or len(services) != len(set(services))
        or services != sorted(services)
        or any(not isinstance(name, str) or name == "" for name in services)
    ):
        raise ScopeError("services must be a sorted list of unique names")
    if not isinstance(catalog, list):
        raise ScopeError("services.json must be a list")
    ops = sorted(
        item["service"]
        for item in catalog
        if isinstance(item, dict)
        and (item.get("group") == OPS_VALIDATION or item.get("validation") == OPS_VALIDATION)
    )
    if services != ops:
        raise ScopeError("manifest services must equal the sorted ops services")


def load_manifest(path: Path | None = None, services_path: Path | None = None) -> dict:
    document = Path(path) if path is not None else manifest_path()
    catalog_path = Path(services_path) if services_path is not None else services_catalog_path()
    try:
        raw = json.loads(document.read_text(encoding="utf-8"))
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ScopeError(f"scope manifest is unreadable: {exc}") from exc
    if not isinstance(raw, dict) or not (REQUIRED_MANIFEST_KEYS <= set(raw) <= MANIFEST_KEYS):
        raise ScopeError("unexpected scope manifest keys")
    if type(raw["schema"]) is not int or raw["schema"] != SCHEMA:
        raise ScopeError("schema must be 1")
    services = raw["services"]
    _check_service_catalog(services, catalog)
    owned = raw["owned"]
    tests = raw["tests"]
    shared = raw["shared"]
    if not isinstance(owned, dict) or set(owned) != set(services):
        raise ScopeError("owned keys must equal services")
    if not isinstance(tests, dict) or set(tests) != set(services):
        raise ScopeError("tests keys must equal services")
    if not isinstance(shared, list):
        raise ScopeError("shared must be a list")
    owned_prefixes: list[tuple[str, str]] = []
    test_prefixes: list[tuple[str, str]] = []
    for name in services:
        service_owned = owned[name]
        service_tests = tests[name]
        if not isinstance(service_owned, list) or not service_owned:
            raise ScopeError(f"{name} owned prefixes must be non-empty")
        if not isinstance(service_tests, list) or not service_tests:
            raise ScopeError(f"{name} test prefixes must be non-empty")
        for prefix in service_owned:
            _check_prefix(prefix)
            owned_prefixes.append((name, prefix))
        for prefix in service_tests:
            _check_prefix(prefix)
            test_prefixes.append((name, prefix))
    for index, (_, left) in enumerate(owned_prefixes):
        for _, right in owned_prefixes[index + 1 :]:
            if _prefix_overlap(left, right):
                raise ScopeError(f"owned prefixes overlap: {left} and {right}")
    for index, (_, left) in enumerate(test_prefixes):
        for _, right in test_prefixes[index + 1 :]:
            if _prefix_overlap(left, right):
                raise ScopeError(f"test prefixes overlap: {left} and {right}")
    _check_shared_inputs(
        raw["host_and_validation_files"],
        shared,
        raw.get("shared_groups", []),
        services,
        owned_prefixes,
    )
    _check_non_runtime(
        raw["non_runtime_prefixes"],
        raw["host_and_validation_files"],
        raw.get("host_and_validation_prefixes", []),
        owned_prefixes,
        _collect_shared_entries(shared, raw.get("shared_groups", []), services),
    )
    return raw


def _path_prefix_overlap(left: str, right: str) -> bool:
    return _matches_prefix(left.rstrip("/"), right) or _matches_prefix(right.rstrip("/"), left)


def _refines_owned(prefix: str, consumers: set[str], owner: str, owned_prefix: str) -> bool:
    return (
        owned_prefix.endswith("/")
        and prefix != owned_prefix
        and prefix.startswith(owned_prefix)
        and owner in consumers
    )


def _collect_shared_entries(shared: list, shared_groups: object, services: list[str]) -> list[tuple[str, set[str]]]:
    if not isinstance(shared_groups, list):
        raise ScopeError("shared_groups must be a list")
    all_consumers = set(services)
    entries: list[tuple[str, set[str]]] = []
    for prefix in shared:
        _check_prefix(prefix)
        entries.append((prefix, all_consumers))
    for group in shared_groups:
        if not isinstance(group, dict) or set(group) != {"services", "prefixes"}:
            raise ScopeError("shared_groups entries must declare services and prefixes")
        members = group["services"]
        prefixes = group["prefixes"]
        if (
            not isinstance(members, list)
            or len(members) < len(("a", "b"))
            or len(members) != len(set(members))
            or members != sorted(members)
            or not set(members) <= all_consumers
        ):
            raise ScopeError("shared_groups services must be a sorted subset of at least two services")
        if not isinstance(prefixes, list) or not prefixes:
            raise ScopeError("shared_groups prefixes must be a non-empty list")
        member_set = set(members)
        for prefix in prefixes:
            _check_prefix(prefix)
            entries.append((prefix, member_set))
    return entries


def _check_shared_inputs(
    host_files: list,
    shared: list,
    shared_groups: object,
    services: list[str],
    owned_prefixes: list[tuple[str, str]],
) -> None:
    shared_entries = _collect_shared_entries(shared, shared_groups, services)
    for index, (left, _) in enumerate(shared_entries):
        for right, _ in shared_entries[index + 1 :]:
            if _path_prefix_overlap(left, right):
                raise ScopeError(f"shared prefixes overlap: {left} and {right}")
    for prefix, consumers in shared_entries:
        for owner, owned_prefix in owned_prefixes:
            if _path_prefix_overlap(prefix, owned_prefix) and not _refines_owned(
                prefix, consumers, owner, owned_prefix
            ):
                raise ScopeError(f"shared overlaps owned: {prefix} and {owned_prefix}")
    if not isinstance(host_files, list):
        raise ScopeError("host_and_validation_files must be a list")
    for path in host_files:
        if not isinstance(path, str) or not path or normalize_path(path) != path:
            raise ScopeError("host and validation files must be canonical repository paths")
        if any(_matches_prefix(path, prefix) for _, prefix in owned_prefixes) or any(
            _matches_prefix(path, prefix) for prefix, _ in shared_entries
        ):
            raise ScopeError(f"host and validation file overlaps a service input: {path}")
    if host_files != sorted(set(host_files)):
        raise ScopeError("host and validation files must be sorted and unique")


def _check_host_prefixes(
    host_prefixes: object,
    non_runtime: list[str],
    owned_prefixes: list[tuple[str, str]],
    shared_entries: list[tuple[str, set[str]]],
) -> None:
    if not isinstance(host_prefixes, list):
        raise ScopeError("host_and_validation_prefixes must be a list")
    checked: list[str] = []
    for prefix in host_prefixes:
        _check_prefix(prefix)
        if any(_path_prefix_overlap(prefix, existing) for existing in checked):
            raise ScopeError(f"host and validation prefixes overlap: {prefix}")
        if any(_matches_prefix(prefix.rstrip("/"), nr) for nr in non_runtime):
            raise ScopeError(f"host and validation prefix matches a non-runtime prefix: {prefix}")
        if any(_matches_prefix(prefix.rstrip("/"), op) for _, op in owned_prefixes) or any(
            _matches_prefix(prefix.rstrip("/"), sp) for sp, _ in shared_entries
        ):
            raise ScopeError(f"host and validation prefix overlaps a service input: {prefix}")
        checked.append(prefix)


def _check_non_runtime(
    prefixes: object,
    host_files: list,
    host_prefixes: object = (),
    owned_prefixes: list[tuple[str, str]] = (),
    shared_entries: list[tuple[str, set[str]]] = (),
) -> None:
    """Doc, skill, and archive-index paths are not image or validation inputs."""
    if not isinstance(prefixes, list):
        raise ScopeError("non_runtime_prefixes must be a list")
    seen: set[str] = set()
    for prefix in prefixes:
        _check_prefix(prefix)
        if prefix in seen:
            raise ScopeError(f"duplicate non-runtime prefix: {prefix}")
        seen.add(prefix)
        for path in host_files:
            if _matches_prefix(path, prefix):
                raise ScopeError(
                    f"host and validation file matches a non-runtime prefix: {path}"
                )
    if host_prefixes != ():
        _check_host_prefixes(host_prefixes, prefixes, list(owned_prefixes), list(shared_entries))


def normalize_path(raw: object) -> str | None:
    """Return a repo-relative path. Empty input is unknown. Absolute or `..` fails."""
    if not isinstance(raw, str):
        raise ScopeError("path must be a string")
    text = raw.replace("\\", "/").strip()
    if text == "":
        return None
    while text.startswith("./"):
        text = text[2:]
    if text.startswith("/") or (len(text) >= 3 and text[1] == ":" and text[2] == "/"):
        raise ScopeError("absolute path refused")
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ScopeError("parent path refused")
        parts.append(part)
    if not parts:
        return None
    return "/".join(parts)


def _matches_prefix(path: str, prefix: str) -> bool:
    if prefix.endswith("/"):
        base = prefix[:-1]
        return path == base or path.startswith(prefix)
    return path == prefix or path.startswith(prefix + "/")


def _is_test_module(path: str) -> bool:
    return (
        not path.startswith("-")
        and path.startswith("tests/")
        and MODULE_RE.fullmatch(path) is not None
    )


def _owned_matches(normalized: str, services: list[str], document: dict) -> list[tuple[str, int]]:
    is_test = _is_test_module(normalized)
    hits: list[tuple[str, int]] = []
    for name in services:
        lengths = [
            len(prefix)
            for prefix in document["owned"][name]
            if _matches_prefix(normalized, prefix)
        ]
        if is_test:
            lengths.extend(
                len(prefix)
                for prefix in document["tests"][name]
                if normalized.startswith(prefix)
            )
        if lengths:
            hits.append((name, max(lengths)))
    return hits


def _shared_matches(normalized: str, services: list[str], document: dict) -> list[tuple[set[str], int]]:
    all_services = set(services)
    hits = [
        (all_services, len(prefix))
        for prefix in document["shared"]
        if _matches_prefix(normalized, prefix)
    ]
    for group in document.get("shared_groups") or ():
        consumers = set(group["services"])
        for prefix in group["prefixes"]:
            if _matches_prefix(normalized, prefix):
                hits.append((consumers, len(prefix)))
    return hits


def _resolve_path_owners(normalized: str, services: list[str], document: dict) -> set[str] | None:
    owned_hits = _owned_matches(normalized, services, document)
    shared_hits = _shared_matches(normalized, services, document)
    if len(shared_hits) > 1:
        raise ScopeError(f"path matches multiple shared groups: {normalized}")
    if owned_hits and shared_hits:
        consumers, shared_len = shared_hits[0]
        if len(owned_hits) == 1:
            owner, owned_len = owned_hits[0]
            if shared_len > owned_len and owner in consumers:
                return consumers
        raise ScopeError(f"path matches owned and shared: {normalized}")
    if len(owned_hits) > 1:
        raise ScopeError(f"path matches multiple services: {normalized}")
    if owned_hits:
        return {owned_hits[0][0]}
    if shared_hits:
        return shared_hits[0][0]
    return None


def _path_scope(paths: list[str] | None, document: dict) -> tuple[list[str], bool]:
    """Return logical image owners and whether a reviewed path requires full validation.

    Paths under non_runtime_prefixes do not select services and do not force full
    validation. Owned and shared paths still win when a prefix also matches them.
    """
    services = list(document["services"])
    host_files = set(document["host_and_validation_files"])
    host_prefixes = list(document.get("host_and_validation_prefixes") or [])
    non_runtime = list(document.get("non_runtime_prefixes") or [])
    chosen: set[str] = set()
    full_validation = False
    saw_runtime = False
    for raw in paths or []:
        normalized = normalize_path(raw) if isinstance(raw, str) else None
        if normalized is None:
            chosen.update(services)
            saw_runtime = True
            continue
        # Exact host_and_validation_files override service test prefixes (e.g. test_checkin_dockerfile_*).
        if raw in host_files:
            full_validation = True
            saw_runtime = True
            continue
        if normalized in host_files:
            chosen.update(services)
            saw_runtime = True
            continue
        owners = _resolve_path_owners(normalized, services, document)
        if owners is not None:
            chosen.update(owners)
            saw_runtime = True
            continue
        if any(_matches_prefix(normalized, prefix) for prefix in non_runtime):
            continue
        # Broad host/migration prefixes run after explicit owned/shared/non-runtime overrides.
        if raw == normalized and any(_matches_prefix(raw, prefix) for prefix in host_prefixes):
            full_validation = True
            saw_runtime = True
            continue
        chosen.update(services)
        saw_runtime = True
    # A known empty diff has no narrower ownership evidence. A diff that only
    # touches non-runtime paths or host-only scripts does not force all images.
    if not paths:
        return services, full_validation
    if not saw_runtime:
        return [], full_validation
    return [name for name in services if name in chosen], full_validation


def affected_services(paths: list[str] | None, manifest: dict | None = None) -> list[str]:
    """Callers must still prove unchanged native inputs for every omitted sibling."""
    document = manifest if manifest is not None else load_manifest()
    owners, _ = _path_scope(paths, document)
    return owners


def required_image_consumers(candidates: list[str], source: Path | None, base: str | None) -> list[str]:
    """Keep a sibling unless its canonical Git build-input fingerprint is unchanged."""
    if not candidates or source is None or not base or not re.fullmatch(r"[0-9a-f]{40}", base):
        return candidates
    fingerprint = runpy.run_path(str(Path(__file__).with_name("input-fingerprint.py")))
    git = fingerprint["LocalGit"](source)
    catalog = fingerprint["load_services"](services_catalog_path())
    needed = []
    for name in candidates:
        before = fingerprint["compute"](git, base, catalog[name])
        after = fingerprint["compute"](git, "HEAD", catalog[name])
        if fingerprint["compare"](before, after) != "unchanged":
            needed.append(name)
    return needed


def _ops_builds(plan: dict) -> list[dict]:
    return [row for row in plan["matrix"] if row.get("validation") == OPS_VALIDATION]


def _ops_validations(plan: dict) -> list[dict]:
    return [row for row in plan["validation_matrix"] if row.get("validation") == OPS_VALIDATION]


def _selection_from(rows: list[dict], services: list[str]) -> list[dict]:
    order = {name: index for index, name in enumerate(services)}
    selected = []
    for row in rows:
        name = row.get("service")
        if name not in order:
            raise ScopeError(f"unknown ops service {name}")
        selected.append(row)
    selected.sort(key=lambda row: order[row["service"]])
    return [
        {
            "service": row["service"],
            "repo": row["repo"],
            "ref": row["ref"],
            "validation": OPS_VALIDATION,
        }
        for row in selected
    ]


def _stamp(row: dict, chosen: list[str]) -> None:
    row["ops_services"] = list(chosen)
    if len(chosen) == 1:
        row["ops_service"] = chosen[0]
    else:
        row.pop("ops_service", None)


def _check_dispatch(dispatch: str, services: list[str]) -> None:
    if dispatch in ("all", OPS_VALIDATION) or dispatch in services:
        return
    # plan-build-targets.sh also accepts non-Ops services and validation groups.
    catalog = services_catalog_path()
    for path in (catalog, catalog.with_name("validation-targets.json")):
        try:
            targets = json.loads(path.read_bytes())
        except (OSError, ValueError) as exc:
            raise ScopeError("无法读取服务清单") from exc
        if any(dispatch in (row["service"], row["group"]) for row in targets):
            return
    raise ScopeError("未知服务或验证目标")


def _checked_plan(plan: dict) -> tuple[dict, list[dict], list[dict]]:
    if not isinstance(plan, dict) or "matrix" not in plan or "validation_matrix" not in plan:
        raise ScopeError("plan is missing matrix or validation_matrix")
    if not isinstance(plan["matrix"], list) or not isinstance(plan["validation_matrix"], list):
        raise ScopeError("plan matrix must be a list")
    if any(not isinstance(row, dict) for key in ("matrix", "validation_matrix") for row in plan[key]):
        raise ScopeError("计划矩阵行必须是对象")
    copied = json.loads(json.dumps(plan))
    builds = _ops_builds(copied)
    validations = _ops_validations(copied)
    if any("repo" not in row or "ref" not in row for row in builds or validations):
        raise ScopeError("服务选择缺少仓库或版本")
    build_names = [row.get("service") for row in builds]
    if not all(isinstance(name, str) and name for name in build_names):
        raise ScopeError("服务名称无效")
    if len(build_names) != len(set(build_names)):
        raise ScopeError("duplicate ops build rows")
    if len(validations) > 1:
        raise ScopeError("duplicate yueops validation rows")
    if builds and len(validations) != 1:
        raise ScopeError("ops builds require exactly one yueops validation row")
    return copied, builds, validations


def _verify_single_service_siblings(
    dispatch: str,
    services: list[str],
    source: Path | None,
    base: str | None,
) -> None:
    if source is None or not base:
        return
    siblings = [name for name in services if name != dispatch]
    stale = required_image_consumers(siblings, source, base)
    if stale:
        affected = ", ".join(stale)
        raise ScopeError(
            f"single-service dispatch {dispatch!r} refused: changes since {str(base)[:12]} "
            f"affect sibling image build inputs ({affected}); dispatch {OPS_VALIDATION!r} instead"
        )


def _unstamped_selection(
    builds: list[dict],
    validations: list[dict],
    services: list[str],
    dispatch: str,
    *,
    explicit: bool,
) -> list[dict]:
    if builds:
        return _selection_from(builds, services)
    if not validations:
        return []
    names = [dispatch] if explicit else services
    return _selection_from(
        [
            {"service": name, "repo": validations[0]["repo"], "ref": validations[0]["ref"]}
            for name in names
        ],
        services,
    )


def _apply_group_selection(
    copied: dict,
    builds: list[dict],
    validations: list[dict],
    services: list[str],
    affected: list[str],
    full_validation: bool,
) -> tuple[dict, list[dict], bool]:
    if builds:
        present = {row["service"] for row in builds}
        chosen = [name for name in services if name in affected and name in present]
        copied["matrix"] = [
            row
            for row in copied["matrix"]
            if row.get("validation") != OPS_VALIDATION or row.get("service") in chosen
        ]
        copied["has_builds"] = len(copied["matrix"]) > 0
    else:
        chosen = [name for name in services if name in affected]
    if not chosen:
        if validations and not affected:
            copied["ops_non_runtime_only"] = True
            copied["ops_source_ref"] = validations[0]["ref"]
        if full_validation:
            for row in copied["validation_matrix"]:
                if row.get("validation") == OPS_VALIDATION:
                    _stamp(row, services)
        else:
            copied["validation_matrix"] = [
                row for row in copied["validation_matrix"] if row.get("validation") != OPS_VALIDATION
            ]
        return copied, [], True
    for row in copied["validation_matrix"]:
        if row.get("validation") == OPS_VALIDATION:
            _stamp(row, services if full_validation else chosen)
    if builds:
        selection = _selection_from(_ops_builds(copied), services)
    else:
        validation = _ops_validations(copied)[0]
        selection = _selection_from(
            [
                {"service": name, "repo": validation["repo"], "ref": validation["ref"]}
                for name in chosen
            ],
            services,
        )
    return copied, selection, True


def filter_plan(
    plan: dict,
    paths: list[str] | None,
    dispatch: str,
    *,
    source: Path | None = None,
    base: str | None = None,
    paths_known: bool = True,
    keep_all: bool = False,
    manifest: dict | None = None,
) -> tuple[dict, list[dict], bool]:
    """Return (plan, selection, stamped). Unstamped plans must be byte-copied."""
    document = manifest if manifest is not None else load_manifest()
    services: list[str] = list(document["services"])
    _check_dispatch(dispatch, services)
    copied, builds, validations = _checked_plan(plan)

    explicit = dispatch in services
    if explicit and not keep_all and paths_known and paths is not None:
        _verify_single_service_siblings(dispatch, services, source, base)
    # An unavailable diff leaves the plan untouched. A known empty diff still
    # needs the full, stamped validation scope from _path_scope.
    if explicit or keep_all or not paths_known or paths is None:
        selection = _unstamped_selection(builds, validations, services, dispatch, explicit=explicit)
        return copied, selection, False

    if not builds and not validations:
        return copied, [], False
    affected, full_validation = _path_scope(paths, document)
    siblings = [name for name in services if name not in affected]
    affected.extend(required_image_consumers(siblings, source, base))
    return _apply_group_selection(copied, builds, validations, services, affected, full_validation)


def owned_modules(
    service: str,
    modules: list[str] | None = None,
    source: Path | None = None,
    manifest: dict | None = None,
) -> list[str]:
    document = manifest if manifest is not None else load_manifest()
    services = list(document["services"])
    if service not in services:
        raise ScopeError(f"unknown service {service}")
    if source is not None:
        tests = Path(source) / "tests"
        if not tests.is_dir():
            raise ScopeError(f"owned selection is empty for {service}")
        modules = sorted(path.relative_to(source).as_posix() for path in tests.rglob("test_*.py"))
    if modules is None:
        raise ScopeError("modules or source required")
    owned: list[str] = []
    for raw in modules:
        relative = str(raw).replace("\\", "/")
        matches = [
            name
            for name in services
            if any(relative.startswith(prefix) for prefix in document["tests"][name])
        ]
        if len(matches) > 1:
            raise ScopeError(f"module matches two services: {relative}")
        if service not in matches:
            continue
        if (
            relative.startswith("-")
            or not relative.startswith("tests/")
            or MODULE_RE.fullmatch(relative) is None
        ):
            raise ScopeError(f"owned module path refused: {relative}")
        owned.append(relative)
    if not owned:
        raise ScopeError(f"owned selection is empty for {service}")
    return owned


def service_verdicts(results: dict[str, str], manifest: dict | None = None) -> dict[str, str]:
    document = manifest if manifest is not None else load_manifest()
    known = set(document["services"])
    parsed: dict[str, str] = {}
    for name, status in results.items():
        if name not in known:
            raise ScopeError(f"unknown service {name}")
        if status not in {"passed", "failed"}:
            raise ScopeError(f"unknown status {status}")
        parsed[name] = status
    return parsed


def assert_promotable(service: str, verdicts: dict[str, str], manifest: dict | None = None) -> None:
    document = manifest if manifest is not None else load_manifest()
    if service not in set(document["services"]):
        raise PromotionRefused(f"unknown service {service}")
    if verdicts.get(service) != "passed":
        raise PromotionRefused(f"{service} selection is not passed")


def verdict_from_outcome(service: str, outcome: str, manifest: dict | None = None) -> dict[str, str]:
    document = manifest if manifest is not None else load_manifest()
    if service not in set(document["services"]):
        raise ScopeError(f"unknown service {service}")
    return {"service": service, "status": "passed" if outcome == "success" else "failed"}


def write_verdict(service: str, outcome: str, output: Path, manifest: dict | None = None) -> None:
    verdict = verdict_from_outcome(service, outcome, manifest)
    path = Path(output)
    if path.name != f"{service}.json":
        raise ScopeError("verdict filename must be the service name")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(verdict, separators=(",", ":")) + "\n", encoding="utf-8")


def load_verdicts(directory: Path, service: str | None = None) -> dict:
    root = Path(directory)
    files = sorted(path for path in root.rglob("*.json") if path.is_file())
    by_service: dict[str, dict] = {}
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ScopeError(f"invalid verdict JSON: {path.name}") from exc
        if not isinstance(data, dict):
            raise ScopeError(f"invalid verdict JSON: {path.name}")
        name = data.get("service")
        status = data.get("status")
        if not isinstance(name, str) or path.name != f"{name}.json":
            raise ScopeError("filename does not match service")
        if status not in {"passed", "failed"}:
            raise ScopeError("status must be passed or failed")
        if name in by_service:
            raise ScopeError(f"duplicate verdict for {name}")
        by_service[name] = data
    if service is None:
        return by_service
    matches = [path for path in files if path.name == f"{service}.json"]
    if len(matches) != 1 or by_service.get(service, {}).get("service") != service:
        raise ScopeError(f"expected exactly one {service}.json")
    return by_service[service]


def image_digests(previous: dict[str, str], plan: dict, new_for_selected: dict[str, str]) -> dict[str, str]:
    selected: list[str] = []
    seen: set[str] = set()
    for row in plan["matrix"]:
        name = row.get("service")
        if not isinstance(name, str) or name in seen:
            raise ScopeError(f"duplicate matrix service {name}")
        seen.add(name)
        selected.append(name)
    extra = set(new_for_selected) - seen
    if extra:
        raise ScopeError(f"digest for service not in matrix: {sorted(extra)}")
    missing = seen - set(new_for_selected)
    if missing:
        raise ScopeError(f"selected service missing a rebuilt digest: {sorted(missing)}")
    result = dict(previous)
    for name in selected:
        digest = new_for_selected[name]
        if not isinstance(digest, str) or DIGEST_RE.fullmatch(digest) is None:
            raise ScopeError(f"rebuilt digest is not sha256 for {name}")
        if previous.get(name) == digest:
            raise ScopeError(f"selected digest unchanged for {name}")
        result[name] = digest
    return result


def changed_paths(source: Path, base: str) -> list[str]:
    if not isinstance(base, str) or len(base) != 40 or any(character not in HEX for character in base):
        raise ScopeError("migration base must be 40 lowercase hex")
    root = str(source)
    listed = subprocess.run(
        ["git", "-C", root, "cat-file", "-e", f"{base}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if listed.returncode != 0:
        raise ScopeError("migration base is not a commit")
    diff = subprocess.run(
        [
            "git",
            "-C",
            root,
            "diff",
            "--name-only",
            "-z",
            "--no-renames",
            base,
            "HEAD",
        ],
        capture_output=True,
        check=False,
    )
    if diff.returncode != 0:
        raise ScopeError("git diff failed")
    # Git names must round-trip through the planner's UTF-8 line file unchanged.
    try:
        paths = diff.stdout.decode("utf-8").split("\0")
    except UnicodeDecodeError as exc:
        raise ScopeError("git diff returned a non-UTF-8 path") from exc
    if paths.pop():
        raise ScopeError("git diff returned an unterminated path")
    for path in paths:
        if path.splitlines() != [path] or normalize_path(path) != path:
            raise ScopeError("git diff returned a noncanonical or multiline path")
    return paths


def _read_plan() -> tuple[bytes, dict]:
    raw = sys.stdin.buffer.read()
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ScopeError("invalid plan JSON") from exc
    if not isinstance(parsed, dict):
        raise ScopeError("invalid plan JSON")
    return raw, parsed


def _write_selection(path: str, selection: list[dict]) -> None:
    Path(path).write_text(json.dumps(selection, separators=(",", ":")) + "\n", encoding="utf-8")


def command_filter_plan(args: argparse.Namespace) -> None:
    raw, parsed = _read_plan()
    if args.keep_all:
        paths = None
    else:
        if not args.paths:
            raise ScopeError("paths file is required")
        path = Path(args.paths)
        if not path.is_file():
            raise ScopeError("paths file is missing")
        content = path.read_text(encoding="utf-8")
        paths = content.splitlines() if content.strip() else []
    updated, selection, stamped = filter_plan(
        parsed,
        paths,
        args.dispatch,
        source=Path(args.source) if args.source else None,
        base=args.base,
        keep_all=args.keep_all,
    )
    if args.selection_output:
        _write_selection(args.selection_output, selection)
    if args.json:
        print(json.dumps({
            "empty_diff": None if paths is None else not paths,
            "selected_services": [row["service"] for row in selection],
        }, sort_keys=True))
        return
    if stamped or updated != parsed:
        sys.stdout.write(json.dumps(updated, separators=(",", ":")) + "\n")
        return
    sys.stdout.buffer.write(raw if raw.endswith(b"\n") else raw + b"\n")


def command_owned_modules(args: argparse.Namespace) -> None:
    modules = owned_modules(args.service, source=Path(args.source))
    if args.json:
        print(json.dumps({"module_count": len(modules), "selected_services": [args.service]}, sort_keys=True))
        return
    for module in modules:
        print(module)


def command_write_verdict(args: argparse.Namespace) -> None:
    write_verdict(args.service, args.outcome, Path(args.output))
    if args.json:
        print(json.dumps({"selected_services": [args.service]}, sort_keys=True))


def command_assert_promotable(args: argparse.Namespace) -> None:
    loaded = load_verdicts(Path(args.verdicts))
    assert_promotable(args.service, {name: item["status"] for name, item in loaded.items()})
    if args.json:
        print(json.dumps({"selected_services": [args.service]}, sort_keys=True))


def command_changed_paths(args: argparse.Namespace) -> None:
    paths = changed_paths(Path(args.source), args.base)
    if args.json:
        print(json.dumps({"changed_path_count": len(paths), "empty_diff": not paths}, sort_keys=True))
        return
    for path in paths:
        print(path)


def build_parser(*, exit_on_error: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="YueOps per-service scope", exit_on_error=exit_on_error)
    parser.add_argument("--json", action="store_true", help="输出结构化诊断信息")
    commands = parser.add_subparsers(dest="command", required=True)

    filter_plan_command = commands.add_parser("filter-plan")
    filter_plan_command.add_argument("--dispatch", required=True)
    filter_plan_command.add_argument("--paths")
    filter_plan_command.add_argument("--source", help="exact checked-out Ops source")
    filter_plan_command.add_argument("--base", help="previous Ops source commit")
    filter_plan_command.add_argument("--keep-all", action="store_true")
    filter_plan_command.add_argument("--selection-output")
    filter_plan_command.set_defaults(func=command_filter_plan)

    owned = commands.add_parser("owned-modules")
    owned.add_argument("--service", required=True)
    owned.add_argument("--source", required=True)
    owned.set_defaults(func=command_owned_modules)

    verdict = commands.add_parser("write-verdict")
    verdict.add_argument("--service", required=True)
    verdict.add_argument("--outcome", required=True)
    verdict.add_argument("--output", required=True)
    verdict.set_defaults(func=command_write_verdict)

    promote = commands.add_parser("assert-promotable")
    promote.add_argument("--service", required=True)
    promote.add_argument("--verdicts", required=True)
    promote.set_defaults(func=command_assert_promotable)

    changed = commands.add_parser("changed-paths")
    changed.add_argument("--source", required=True)
    changed.add_argument("--base", required=True)
    changed.set_defaults(func=command_changed_paths)
    for command in commands.choices.values():
        command.exit_on_error = exit_on_error
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出结构化诊断信息")
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = build_parser(exit_on_error="--json" not in argv).parse_args(argv)
    except argparse.ArgumentError:
        print(json.dumps({"error": "命令参数无效"}, ensure_ascii=False), file=sys.stderr)
        return 2
    try:
        args.func(args)
    except (ScopeError, OSError, ValueError) as exc:
        if args.json:
            print(json.dumps({"error": "无法确定服务范围，请检查服务名称和输入文件"}, ensure_ascii=False), file=sys.stderr)
        else:
            print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
