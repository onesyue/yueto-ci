"""Input hashes, recipe hashes and advisory feedback manifests."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import importlib.util
import json
import os
import re
import sys
import types
from pathlib import Path, PurePosixPath

from .constants import (
    BUILD_JOB,
    FEEDBACK_SCHEMA,
    FULL_GATES,
    IDENTITY_BUILD_ARGS,
    RECIPE_SCHEMA,
    ROOT,
    SCHEMA,
    SHA40,
    TOOLCHAIN_PIN_FILES,
    Unknown,
)
from .dockerfile import parse_dockerfile, selected
from .ignore import IgnoreRules, _clean
from .tree import GitHubTree, LocalGit


def _digest(payload: object) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()


def load_services(path: Path | None = None, *, require_unique: bool = False) -> dict[str, dict]:
    data = json.loads((path or ROOT / "services.json").read_text(encoding="utf-8"))
    services = {entry["service"]: entry for entry in data}
    if require_unique and len(services) != len(data):
        raise ValueError("duplicate service name")
    return services


_UI_UNITS = None


def _ui_units():
    """The static-unit catalog. Loaded lazily so non-UI fingerprints stay import-free."""
    global _UI_UNITS
    if _UI_UNITS is None:
        spec = importlib.util.spec_from_file_location(
            "ui_static_units_for_fingerprint", ROOT / "scripts" / "ui_static_units.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)  # type: ignore[union-attr]
        _UI_UNITS = module
    return _UI_UNITS


def _ui_scope(entry: dict) -> str | None:
    """Unit path for a ui-* service; None for every other service.

    Non-UI services never load the catalog, so a vendored copy without
    scripts/ui_static_units.py (yueops scripts/lib) keeps working. A ui-*
    service whose catalog cannot be loaded is unknown, never widened.
    """
    service = entry.get("service")
    if not isinstance(service, str) or not service.startswith("ui-"):
        return None
    try:
        units = _ui_units()
    except (OSError, ImportError) as exc:
        raise Unknown(f"{service} static-unit catalog unavailable: {exc}") from exc
    try:
        return units.unit_scope(entry)
    except units.ScopeError as exc:
        raise Unknown(str(exc)) from exc


def _control_blob(source, tree: dict, path: str) -> bytes:
    # A symlink blob contains its target name, never the bytes of that file.
    mode, kind, oid = tree[path]
    if mode == "120000":
        raise Unknown(f"{path} is a symlink")
    if kind != "blob" or mode not in ("100644", "100755"):
        raise Unknown(f"{path} is not a regular file")
    return source.blob(oid)


def _tree_paths(tree: dict) -> list[str]:
    for path in tree:
        if (not isinstance(path, str) or "\x00" in path or
                any(part in ("", ".", "..") for part in path.split("/"))):
            raise Unknown("unsafe tree path")
        path.encode("utf-8")  # LocalGit preserves undecodable bytes via surrogateescape.
    return sorted(tree)


def _check_source_links(tree: dict, paths: list[str], sources: list[str]) -> None:
    # Git records a link itself, never its children. Match only prefixes of
    # equal depth so a link *inside* a copied directory remains a normal row.
    parents: dict[int, list[str]] = {}
    for src in sources:
        for parent in PurePosixPath(src).parents:
            if parent.parts:
                parents.setdefault(len(parent.parts), []).append(str(parent))
    if parents:
        for path in paths:
            if tree[path][0] == "120000" and selected(path, parents.get(path.count("/") + 1, [])):
                raise Unknown(f"build source traverses symlink {path}")


def compute(source, rev: str, entry: dict, *, details: bool = False) -> dict:
    """Return the input fingerprint or an unknown reason.

    Set details to retain control object IDs, context rows and selection skips.
    These are never added to either hash or the default result.
    """
    result: dict = {"schema": SCHEMA, "service": entry["service"], "revision": rev}
    try:
        if entry.get("context", ".") != ".":
            raise Unknown(f"non-root build context {entry.get('context')!r} is not modelled")
        path = entry.get("dockerfile")
        if (not isinstance(path, str) or not path.strip() or path.startswith("/") or
                ".." in path.split("/") or "\x00" in path):
            raise Unknown("unsafe Dockerfile path")
        dockerfile = _clean(path)
        # Reject duplicate API paths before they collapse into a last-wins map.
        tree = (source.entries(rev, strict=True) if isinstance(source, GitHubTree)
                else source.entries(rev))
        paths = _tree_paths(tree)
        if dockerfile not in tree:
            raise Unknown(f"{dockerfile} not present at {rev[:12]}")
        facts = parse_dockerfile(_control_blob(source, tree, dockerfile).decode("utf-8"))
        result["caveats"] = facts.caveats
        if facts.problems:
            raise Unknown("; ".join(facts.problems))
        specific = dockerfile + ".dockerignore"
        ignore_path = specific if specific in tree else (".dockerignore" if ".dockerignore" in tree else "")
        rules = IgnoreRules()
        if ignore_path:
            rules = IgnoreRules.parse(_control_blob(source, tree, ignore_path).decode("utf-8"))
        docker_dir = dockerfile.rpartition("/")[0]
        dead = [
            p for p in paths
            if p.rpartition("/")[0] == docker_dir and p.rsplit("/", 1)[-1] == ".dockerignore"
            and p != ignore_path
        ]
        attributes = [p for p in paths if p.rsplit("/", 1)[-1] == ".gitattributes"]
        for attr in attributes:
            if re.search(rb"(^|\s)filter=", _control_blob(source, tree, attr)):
                raise Unknown(f"{attr} declares a checkout filter")
        _check_source_links(tree, paths, facts.sources)
        scope = _ui_scope(entry)

        def in_unit(path: str) -> bool:
            return scope is None or _ui_units().path_in_unit(path, scope, dockerfile)

        if scope is not None:
            escaped = sorted(
                src for src in set(facts.sources)
                if not (src == scope or src.startswith(scope + "/"))
            )
            if escaped:
                raise Unknown(
                    f"{entry['service']} build inputs escape {scope}: {', '.join(escaped[:6])}"
                )
            attributes = [path for path in attributes if in_unit(path)]
            dead = [path for path in dead if in_unit(path)]
            if ignore_path and not in_unit(ignore_path):
                ignore_path = ""
        files, context_rows, skipped = [], [], []
        for path in paths:
            if not in_unit(path):
                reason = "outside_scope"
            elif rules.ignored(path):
                reason = "ignored"
            else:
                mode, kind, oid = tree[path]
                if kind in ("blob", "commit"):
                    context_rows.append([path, mode, oid])
                if selected(path, facts.sources):
                    files.append([path, mode, oid])
                    continue
                reason = "not_selected"
            if details:
                skipped.append({"path": path, "reason": reason})
        if details:
            result["skipped"] = skipped
        context_tree = _digest(context_rows)
        if not files:
            raise Unknown("no build-context file selected (scan floor)")
        payload = {
            "schema": SCHEMA,
            "context": ".",
            "dockerfile": [dockerfile, tree[dockerfile][2]],
            "ignore": [ignore_path, tree[ignore_path][2]] if ignore_path else None,
            "gitattributes": [[p, tree[p][2]] for p in attributes],
            "files": files,
        }
        result.update(
            fingerprint=_digest(payload),
            dockerfile=dockerfile,
            ignore_file=ignore_path or None,
            dead_ignore_files=dead,
            sources=sorted(set(facts.sources)),
            external_images=sorted(set(facts.external_images)),
            base_images=sorted(set(facts.external_images)),
            build_args=list(facts.build_args),
            context_tree=context_tree,
            context_count=len(context_rows),
            file_count=len(files),
            files=files,
        )
        if details:
            result["metadata"] = {k: payload[k] for k in ("dockerfile", "ignore", "gitattributes")}
            result["context_files"] = context_rows
    except Unknown as exc:
        result["unknown"] = str(exc)
    except UnicodeError:
        result["unknown"] = "invalid UTF-8 in a build input path, Dockerfile or ignore file"
    return result


def static_build_args(job: str) -> list | None:
    """Classify one build-args block. Identity values stay out of the key.

    VERSION, COMMIT and BUILD_TIME are source identity: a reused image keeps
    the revision it was built with, so a different runtime SHA is not an input.
    Other name=value lines are values. Lines that still contain an Actions
    expression are recorded as text. Missing identity names are unprovable.
    """
    lines = job.splitlines()
    start = None
    base_indent = 0
    for index, line in enumerate(lines):
        stripped = line.lstrip(" ")
        if stripped.startswith("build-args:"):
            start = index
            base_indent = len(line) - len(stripped)
            break
    if start is None:
        return None
    classified: list = []
    seen: set[str] = set()
    for line in lines[start + 1:]:
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent <= base_indent:
            break
        raw = line.strip()
        name, sep, value = raw.partition("=")
        if sep and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) and name in IDENTITY_BUILD_ARGS:
            classified.append(["source-identity", name])
            seen.add(name)
            continue
        if "${{" in raw:
            classified.append(["expression", raw])
            continue
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            return None
        classified.append(["value", name, value])
    if seen != set(IDENTITY_BUILD_ARGS):
        return None
    return classified


def _toolchain_pins(toolchain: dict) -> list | None:
    if set(toolchain) != set(TOOLCHAIN_PIN_FILES):
        return None
    pins = []
    for path in TOOLCHAIN_PIN_FILES:
        text = toolchain[path]
        if not isinstance(text, str):
            return None
        pins.append([path, hashlib.sha256(text.encode()).hexdigest()])
    return pins


def recipe(entry: dict, workflow_text: str, toolchain: dict | None = None) -> dict:
    match = BUILD_JOB.search(workflow_text)
    if not match:
        return {"schema": RECIPE_SCHEMA, "unknown": "build job not found in build.yml"}
    stable = {k: v for k, v in entry.items() if k != "ref"}
    job = match.group(0).rstrip()
    payload: dict = {"schema": RECIPE_SCHEMA, "service": stable, "build_job": job}
    if toolchain is not None:
        pins = _toolchain_pins(toolchain)
        if pins is None:
            return {"schema": RECIPE_SCHEMA, "unknown": "toolchain pins are not provable"}
        args = static_build_args(job)
        if args is None:
            return {"schema": RECIPE_SCHEMA, "unknown": "build args are not provable"}
        payload["toolchain_pins"] = pins
        payload["build_args"] = args
    return {"schema": RECIPE_SCHEMA, "fingerprint": _digest(payload)}


def compare(base: dict, head: dict) -> str:
    """unchanged | changed | unknown -- unknown never collapses into unchanged."""
    if "unknown" in base or "unknown" in head or "fingerprint" not in base or "fingerprint" not in head:
        return "unknown"
    return "unchanged" if base["fingerprint"] == head["fingerprint"] else "changed"


def changed_paths(base: dict, head: dict) -> list[str]:
    a = {p: (m, o) for p, m, o in base.get("files", [])}
    b = {p: (m, o) for p, m, o in head.get("files", [])}
    return sorted(p for p in a.keys() | b.keys() if a.get(p) != b.get(p))


def explain(snapshot: dict, *, diagnostics: bool = False) -> dict:
    """Summarize a compute() result without file contents or ARG defaults."""
    fields = (
        "schema", "service", "revision", "fingerprint", "context_tree", "unknown",
        "file_count", "context_count", "dockerfile", "ignore_file", "metadata",
        "sources", "base_images",
    )
    summary = {key: snapshot[key] for key in fields if key in snapshot}
    if "build_args" in snapshot:
        summary["build_arg_names"] = [name for name, _ in snapshot["build_args"]]
    if diagnostics and "skipped" in snapshot:
        summary["files"] = [
            {"path": path, "mode": mode, "oid": oid}
            for path, mode, oid in snapshot.get("files", [])
        ]
        summary["skipped"] = snapshot["skipped"]
    return summary


def _file_diff(before: list, after: list) -> dict:
    a = {p: (mode, oid) for p, mode, oid in before}
    b = {p: (mode, oid) for p, mode, oid in after}
    common = sorted(a.keys() & b.keys())
    return {
        "added": sorted(b.keys() - a.keys()),
        "removed": sorted(a.keys() - b.keys()),
        "modified": [p for p in common if a[p][1] != b[p][1]],
        "mode_changed": [p for p in common if a[p][0] != b[p][0]],
    }


def diff(base: dict, head: dict, *, diagnostics: bool = False) -> dict:
    """Explain both COPY-scoped comparison and context-only reuse misses."""
    inputs = compare(base, head)
    reasons = []
    result = {
        "inputs": inputs, "context": "unknown", "reasons": reasons,
        "base": explain(base, diagnostics=diagnostics), "head": explain(head, diagnostics=diagnostics),
    }
    if inputs == "unknown":
        reasons.append("unknown")
        return result
    if inputs == "changed":
        if "metadata" in base and "metadata" in head:
            for key in ("dockerfile", "ignore", "gitattributes"):
                if base["metadata"][key] != head["metadata"][key]:
                    reasons.append(key)
        for key in ("sources", "base_images", "build_args", "files"):
            if base.get(key) != head.get(key):
                reasons.append(key)
        if not reasons:
            reasons.append("fingerprint")
    if "context_tree" in base and "context_tree" in head:
        if base["context_tree"] != head["context_tree"]:
            reasons.append("context_tree")
            result["context"] = "changed"
        else:
            result["context"] = "unchanged"
    for key in ("files", "context_files"):
        if key in base and key in head:
            result[key] = _file_diff(base[key], head[key])
    return result


def verdict(inputs: str, recipe_state: str) -> str:
    if inputs == "unchanged" and recipe_state == "unchanged":
        return "would-skip"
    if inputs == "unknown" or recipe_state == "unknown":
        return "would-build (unknown)"
    return "would-build"


def _feedback_policy(filename: str):
    if filename == "pytest-shards.py":
        # Two attributes only. Callers patch this object; the package is not re-exported.
        if str(ROOT / "scripts") not in sys.path:
            sys.path.insert(0, str(ROOT / "scripts"))
        from pytest_shards.config import NATIVE_TARGETS
        from pytest_shards.support import safe_module
        return types.SimpleNamespace(safe_module=safe_module, NATIVE_TARGETS=NATIVE_TARGETS)
    spec = importlib.util.spec_from_file_location(filename, ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _feedback_tree(source, revision: str) -> dict:
    # The existing readers address committed Git objects, never working bytes.
    try:
        if source.resolve(revision) != revision:
            raise Unknown("tree revision differs from the exact requested commit")
        tree = (source.entries(revision, strict=True) if isinstance(source, GitHubTree)
                else source.entries(revision))
    except (Unknown, ValueError, KeyError, TypeError, AttributeError, OSError,
            UnicodeError, http.client.HTTPException) as exc:
        # Reader exceptions can contain an API URL, response body or local path.
        raise Unknown("committed tree unavailable: " + type(exc).__name__) from exc
    if not isinstance(tree, dict):
        raise Unknown("malformed complete tree")
    for path, entry in tree.items():
        if (not isinstance(path, str) or not path or
                PurePosixPath(path).as_posix() != path or path.startswith("/") or
                ".." in PurePosixPath(path).parts or any(ord(c) < 32 for c in path)):
            raise Unknown("unsafe tree path")
        if (not isinstance(entry, (tuple, list)) or len(entry) != 3 or
                (entry[0], entry[1]) not in {
                    ("100644", "blob"), ("100755", "blob"),
                    ("120000", "blob"), ("160000", "commit"),
                } or not isinstance(entry[2], str) or not SHA40.fullmatch(entry[2])):
            raise Unknown("malformed tree object")
    return tree


def _feedback_changes(base: dict, head: dict) -> list[dict]:
    def object_id(value):
        return dict(zip(("mode", "kind", "oid"), value)) if value is not None else None

    return [
        {"path": path, "operation": "add" if path not in base else
         "delete" if path not in head else "modify",
         "before": object_id(base.get(path)), "after": object_id(head.get(path))}
        for path in sorted(base.keys() | head.keys()) if base.get(path) != head.get(path)
    ]


def feedback_manifest(source, base: str, matrix: list, validators: list, context: dict) -> dict:
    """Report full source differences and useful modules, never a release verdict."""
    result = {
        "schema": FEEDBACK_SCHEMA, "preliminary": True, "release_admission": False,
        "status": "UNKNOWN", "comparison_complete": False,
        "inputs": {"source_repository": "onesyue/yueops",
                   "base": base if isinstance(base, str) and SHA40.fullmatch(base) else None,
                   "head": None, "baseline_origin": "explicit-previous-source",
                   **{k: context.get(k) if isinstance(context.get(k), str) and
                      re.fullmatch(r"[0-9a-f]+", context[k]) else None
                      for k in ("policy_commit", "run_id", "run_attempt")}},
        "full_validation_obligations": [], "obligation_inventory_complete": False,
        "changed_paths": None, "changed_count": None, "changed_paths_sha256": None,
        "selected_obligations": [],
        "fallback": {"scope": "full-gate", "gate_ids": list(FULL_GATES),
                     "reasons": []},
    }
    try:
        if (set(context) != {"policy_commit", "run_id", "run_attempt"} or
                not isinstance(context["policy_commit"], str) or
                not SHA40.fullmatch(context["policy_commit"]) or
                any(not isinstance(context[k], str) or
                    not re.fullmatch(r"[1-9][0-9]*", context[k])
                    for k in ("run_id", "run_attempt"))):
            raise Unknown("missing or malformed policy/run identity")
        if (not isinstance(matrix, list) or not isinstance(validators, list) or
                not validators or
                not all(isinstance(row, dict) for row in matrix + validators)):
            raise Unknown("missing or malformed target matrices")
        if not all(isinstance(row.get("validation"), str) and
                   re.fullmatch(r"[a-z0-9-]+", row["validation"]) for row in matrix + validators):
            raise Unknown("invalid validator identity")
        jobs = _feedback_policy("verification-evidence.py").validation_job_names(validators)
        if len(jobs) != len(set(jobs)) or not all(re.fullmatch(r"[a-z0-9-]+", j) for j in jobs):
            raise Unknown("duplicate or malformed validation obligations")
        result["full_validation_obligations"] = jobs
        result["obligation_inventory_complete"] = True
        result["inputs"].update(build_matrix_sha256=_digest(matrix),
                                validation_matrix_sha256=_digest(validators))
        images = [row for row in matrix if row.get("validation") == "yueops"]
        ops = [row for row in validators if row["validation"] == "yueops"]
        if not images and not ops:
            result["status"] = "NOT_APPLICABLE"
            result["fallback"]["reasons"] = ["No Ops target; no Ops acceptance is claimed."]
        else:
            if not images or not ops:
                raise Unknown("Ops image and validator selections differ")
            if any(row.get("node_profile") or (row.get("ops_role") not in (None, "legacy") and
                   (not isinstance(row["ops_role"], str) or not re.fullmatch(
                       r"reference(?:-(?:serial|ordinary-[0-9]{3}))?|native|serial|ordinary-[0-9]{3}", row["ops_role"])))
                   for row in ops):
                raise Unknown("invalid Ops validator role")
            services = [row.get("service") for row in images]
            if (not all(isinstance(name, str) and name in {
                    "yueops-web", "checkin-api", "yue-bot"} for name in services) or
                    len(services) != len(set(services))):
                raise Unknown("duplicate or unsupported Ops image selection")
            if (any(row.get("repo") != "onesyue/yueops" or
                    not isinstance(row.get("ref"), str) or
                    not SHA40.fullmatch(row["ref"]) for row in images + ops) or
                    len({row["ref"] for row in images + ops}) != 1):
                raise Unknown("Ops repository/head identities differ or are not exact")
            head = images[0]["ref"]
            result["inputs"]["head"] = head
            if result["inputs"]["base"] is None:
                raise Unknown("baseline must be an explicit exact source commit")
            before, after = _feedback_tree(source, base), _feedback_tree(source, head)
            changes = _feedback_changes(before, after)
            policy = _feedback_policy("pytest-shards.py")
            selected, reasons = [], []
            for change in changes:
                path, old, new = change["path"], change["before"], change["after"]
                regular = all(obj is not None and obj["mode"] in ("100644", "100755")
                              and obj["kind"] == "blob" for obj in (old, new))
                if (policy.safe_module(path) and path not in policy.NATIVE_TARGETS
                        and change["operation"] == "modify" and regular):
                    selected.append({
                        "id": "pytest-module:" + path, "path": path,
                        "reason": "Modified owned whole test module; dependent coverage is unproved.",
                        "trigger_paths": [path],
                    })
                    reasons.append({"path": path, "reason": "transitive-test-mapping-unknown"})
                else:
                    reasons.append({"path": path, "reason":
                                    "test-inventory-or-native-change" if policy.safe_module(path)
                                    else "shared-generated-dependency-or-unclassified-input"})
            result.update(
                status="COMPLETE", comparison_complete=True, changed_paths=changes,
                changed_count=len(changes), changed_paths_sha256=_digest(changes),
                selected_obligations=selected,
            )
            result["fallback"]["reasons"] = reasons or [
                "No source difference; full and time-dependent obligations remain required."
            ]
    except (Unknown, ValueError, KeyError, TypeError, OSError, UnicodeError,
            http.client.HTTPException) as exc:
        # No credentials, remote response body or exception-supplied URL enters
        # the manifest. A failed comparison is never an empty change set.
        reason = str(exc) if isinstance(exc, Unknown) else type(exc).__name__
        result["fallback"]["reasons"] = ["Comparison unavailable: " + reason[:240]]
    result["manifest_sha256"] = _digest(result)
    return result


def validate_feedback_manifest(value: dict) -> None:
    """Check the actual persisted advisory contract without admitting a gate."""
    payload = dict(value)
    digest = payload.pop("manifest_sha256", None)
    if (digest != _digest(payload) or value.get("schema") != FEEDBACK_SCHEMA or
            value.get("preliminary") is not True or value.get("release_admission") is not False or
            value.get("fallback", {}).get("scope") != "full-gate" or
            value["fallback"].get("gate_ids") != FULL_GATES or not value["fallback"].get("reasons")):
        raise Unknown("invalid advisory manifest or missing full-gate fallback")
    if value.get("status") == "COMPLETE":
        changes = value.get("changed_paths")
        if (value.get("comparison_complete") is not True or
                value.get("obligation_inventory_complete") is not True or
                not value.get("full_validation_obligations") or
                not isinstance(changes, list) or value.get("changed_count") != len(changes) or
                value.get("changed_paths_sha256") != _digest(changes)):
            raise Unknown("incomplete advisory comparison")
    elif (value.get("status") not in ("UNKNOWN", "NOT_APPLICABLE") or
          value.get("comparison_complete") is not False or
          value.get("changed_paths") is not None or value.get("changed_count") is not None or
          value.get("changed_paths_sha256") is not None or value.get("selected_obligations")):
        raise Unknown("unavailable comparison mislabeled as a selection")


def feedback_command(args: argparse.Namespace) -> int:
    source = LocalGit(args.repo) if args.repo else GitHubTree(
        "onesyue/yueops", os.environ.get("GH_API_TOKEN", ""))
    context = {"policy_commit": args.policy_commit,
               "run_id": args.run_id, "run_attempt": args.run_attempt}
    # Malformed JSON must still produce an explicit UNKNOWN artifact.
    try:
        matrix, validators = json.loads(args.matrix), json.loads(args.validation_matrix)
    except ValueError:
        matrix, validators = None, None
    value = feedback_manifest(source, args.base, matrix, validators, context)
    validate_feedback_manifest(value)
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, sort_keys=True)
        handle.write("\n")
    print(f"affected-feedback: {value['status']}; preliminary only; full gate required")
    return 3 if value["status"] == "UNKNOWN" else 0


def main(argv: list[str] | None = None) -> int:
    """Local diagnostics, independent of the CI and release CLI contracts."""
    parser = argparse.ArgumentParser(
        description="Explain, compare or audit local build inputs.",
        epilog="Exit 0 for clean, 1 for drift, 2 for usage errors, 3 for unknown inputs.",
    )
    parser.add_argument("--repo", default=".", help="local Git checkout")
    parser.add_argument("--service", required=True)
    parser.add_argument("--services", type=Path, help="alternate services.json")
    parser.add_argument("--head", "--rev", default="HEAD", help="revision to explain (default HEAD)")
    parser.add_argument("--base", help="compare this revision with --head")
    parser.add_argument("--verify-cache-key", action="store_true",
                        help="recompute the committed input and context keys in reverse tree order")
    parser.add_argument("--diagnose-strays", action="store_true",
                        help="classify untracked and Git-ignored paths using committed build rules")
    parser.add_argument(
        "--json", action="store_true",
        help="include sorted COPY/ADD/bind files and skip reasons in JSON; controls are in metadata",
    )
    args = parser.parse_args(argv)
    audit = args.verify_cache_key or args.diagnose_strays
    if audit and args.base is not None:
        parser.error("--base cannot be combined with a single-revision audit")
    try:
        entry = load_services(args.services, require_unique=audit)[args.service]
    except KeyError:
        parser.error(f"unknown service {args.service}")
    except (OSError, ValueError, TypeError) as exc:
        parser.error(f"cannot load services file: {exc}")
    if not isinstance(entry.get("dockerfile"), str) or not entry["dockerfile"].strip():
        parser.error(f"missing Dockerfile path for service {args.service}")
    git = LocalGit(args.repo)

    def snapshot(rev: str) -> dict:
        try:
            return compute(git, git.resolve(rev), entry, details=True)
        except Unknown as exc:
            return {"service": args.service, "revision": rev, "unknown": str(exc)}

    if audit:
        from .audit import inspect_local

        report, code = inspect_local(args.repo, args.head, entry,
                                     verify=args.verify_cache_key, strays=args.diagnose_strays)
    elif args.base is None:
        report = explain(snapshot(args.head), diagnostics=args.json)
        code = 3 if "unknown" in report else 0
    else:
        head = snapshot(args.head)
        report = diff(snapshot(args.base), head, diagnostics=args.json)
        code = 3 if report["inputs"] == "unknown" else int(bool(report["reasons"]))
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    elif args.base is None:
        for key, value in report.items():
            print(f"{key}: {value}")
    else:
        print(f"{args.service} inputs: {report['inputs']}, context: {report['context']}")
        for side in ("base", "head"):
            if "unknown" in report[side]:
                print(f"{side}: {report[side]['unknown']}")
        for reason in report["reasons"]:
            print(f"  {reason}")
        for key in ("files", "context_files"):
            for change, paths in report.get(key, {}).items():
                for path in paths:
                    print(f"  {key} {change}: {path!r}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
