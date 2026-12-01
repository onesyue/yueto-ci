"""Decide whether a promoted image can be reused, then confirm its provenance.

The planner is pure once both fingerprints and recipes are known. Network and
git reads stay in the CLI. Any doubt returns a build decision; only a verified
match may skip the rebuild.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path as _ConstantsPath

_CI_LIB = str(_ConstantsPath(__file__).resolve().parents[1] / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import GITHUB_HTTPS_ORIGIN

from .constants import RECIPE_SCHEMA, SHA40, TOOLCHAIN_PIN_FILES, Unknown
from .fingerprint import compare, compute, recipe
from .shadow import ghcr_latest, provenance_builder, workflow_at
from .tree import GitHubTree, LocalGit

POLICY_REPO = "onesyue/yueto-ci"
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def builder_prefix(repo: str = POLICY_REPO) -> str:
    return f"{GITHUB_HTTPS_ORIGIN}/{repo}/.github/workflows/build.yml@"


def plan_reuse(
    *,
    force: bool,
    head_fp: dict,
    promoted_fp: dict,
    head_recipe: dict,
    promoted_recipe: dict,
    digest: str,
    builder: str,
) -> dict:
    """Return a reuse or build decision. Unknown never becomes reuse."""
    if force:
        return _build("force_rebuild")
    inputs = compare(head_fp, promoted_fp)
    if inputs != "unchanged":
        return _build("unknown" if inputs == "unknown" else "inputs")
    for extra_key in ("context_tree", "base_images", "build_args"):
        if extra_key in head_fp or extra_key in promoted_fp:
            if head_fp.get(extra_key) != promoted_fp.get(extra_key):
                return _build("inputs")
    recipes = compare(head_recipe, promoted_recipe)
    if recipes != "unchanged":
        return _build("recipe")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        return _build("digest")
    if not isinstance(builder, str) or not SHA40.fullmatch(builder):
        return _build("builder")
    return {
        "decision": "reuse",
        "digest": digest,
        "reason": "match",
        "builder": builder,
        "fingerprint": head_fp["fingerprint"],
    }


def _build(reason: str) -> dict:
    return {
        "decision": "build",
        "digest": "",
        "reason": reason,
        "builder": "",
        "fingerprint": "",
    }


def _statements(payload):
    if isinstance(payload, list):
        found = []
        for item in payload:
            found.extend(_statements(item))
        return found
    if not isinstance(payload, dict):
        raise Unknown("provenance payload is not a statement")
    wrapped = payload.get("verificationResult")
    if isinstance(wrapped, dict):
        statement = wrapped.get("statement")
        if not isinstance(statement, dict):
            raise Unknown("provenance payload is not a statement")
        return [statement]
    if "predicate" in payload or "subject" in payload:
        return [payload]
    raise Unknown("provenance payload is not a statement")


def _subject_matches(statement: dict, digest: str) -> bool:
    hex_digest = digest.split(":", 1)[1]
    subjects = statement.get("subject")
    if isinstance(subjects, dict):
        subjects = [subjects]
    if not isinstance(subjects, list):
        return False
    for subject in subjects:
        if not isinstance(subject, dict):
            continue
        found = subject.get("digest")
        if isinstance(found, dict):
            value = found.get("sha256", "")
        elif isinstance(found, str):
            value = found
        else:
            continue
        if value == hex_digest or value == digest:
            return True
    return False


def _statement_commit(statement: dict) -> str:
    try:
        deps = statement["predicate"]["buildDefinition"]["resolvedDependencies"]
        builder = statement["predicate"]["runDetails"]["builder"]["id"]
    except (KeyError, TypeError) as exc:
        raise Unknown("provenance statement is incomplete") from exc
    if not isinstance(builder, str) or not builder.startswith(builder_prefix()):
        raise Unknown("provenance builder is not this workflow")
    if not isinstance(deps, list):
        raise Unknown("provenance dependencies are incomplete")
    found = []
    for dep in deps:
        if not isinstance(dep, dict):
            continue
        digest = dep.get("digest")
        commit = digest.get("gitCommit", "") if isinstance(digest, dict) else ""
        if isinstance(commit, str) and SHA40.fullmatch(commit):
            found.append(commit)
    if not found:
        raise Unknown("provenance has no git commit")
    if len(set(found)) != 1:
        raise Unknown("provenance commits disagree")
    return found[0]


def confirmed_builder(payload, digest: str) -> str:
    """Return the one git commit named by a verified provenance statement."""
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise Unknown("digest is not sha256")
    commits = []
    for statement in _statements(payload):
        if not isinstance(statement, dict) or not _subject_matches(statement, digest):
            continue
        commits.append(_statement_commit(statement))
    if not commits:
        raise Unknown("provenance subject does not match the digest")
    if len(set(commits)) != 1:
        raise Unknown("provenance commits disagree")
    return commits[0]


def _safe_reason(exc: BaseException) -> str:
    if not isinstance(exc, Unknown):
        return type(exc).__name__
    text = str(exc)
    lowered = text.lower()
    if "://" in text or "token" in lowered or "bearer" in lowered or "authorization" in lowered:
        return "Unknown"
    return text[:180]


def _emit(decision: dict) -> None:
    print(json.dumps(decision, sort_keys=True))


def _pins_local(source: LocalGit, rev: str) -> dict[str, str]:
    tree = source.entries(rev)
    pins = {}
    for path in TOOLCHAIN_PIN_FILES:
        entry = tree.get(path)
        if entry is None or entry[1] != "blob":
            raise Unknown("toolchain pin file is missing")
        pins[path] = source.blob(entry[2]).decode("utf-8")
    return pins


def _pins_github(api: GitHubTree, rev: str) -> dict[str, str]:
    tree = api.entries(rev)
    pins = {}
    for path in TOOLCHAIN_PIN_FILES:
        entry = tree.get(path)
        if entry is None or entry[1] != "blob":
            raise Unknown("toolchain pin file is missing")
        pins[path] = api.blob(entry[2]).decode("utf-8")
    return pins


def _local_workflow(source: LocalGit, rev: str) -> tuple[str, dict]:
    tree = source.entries(rev)
    workflow = tree.get(".github/workflows/build.yml")
    services_blob = tree.get("services.json")
    if workflow is None or services_blob is None:
        raise Unknown("policy checkout has no build workflow")
    text = source.blob(workflow[2]).decode("utf-8")
    services = {entry["service"]: entry for entry in json.loads(source.blob(services_blob[2]))}
    return text, services


def _reuse_plan_io(args: argparse.Namespace) -> dict:
    policy = LocalGit(args.policy)
    policy_rev = policy.resolve("HEAD")
    workflow_text, services = _local_workflow(policy, policy_rev)
    if args.service not in services:
        raise Unknown("unknown service")
    entry = services[args.service]
    head_recipe = recipe(entry, workflow_text, toolchain=_pins_local(policy, policy_rev))

    source = LocalGit(args.repo)
    head = source.resolve(args.rev)
    head_fp = compute(source, head, entry)

    digest, promoted_rev = ghcr_latest(
        args.service,
        os.environ.get("GHCR_USER", ""),
        os.environ.get("GHCR_PASSWORD", ""),
    )
    promoted_fp = compute(source, source.resolve(promoted_rev), entry)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    builder = provenance_builder(digest, token)
    old_text, old_services = workflow_at(builder, token)
    old_pins = _pins_github(GitHubTree(POLICY_REPO, token), builder)
    if args.service not in old_services:
        promoted_recipe = {"schema": RECIPE_SCHEMA, "unknown": "service absent"}
    else:
        promoted_recipe = recipe(old_services[args.service], old_text, toolchain=old_pins)
    return plan_reuse(
        force=False,
        head_fp=head_fp,
        promoted_fp=promoted_fp,
        head_recipe=head_recipe,
        promoted_recipe=promoted_recipe,
        digest=digest,
        builder=builder,
    )


def reuse_plan_command(args: argparse.Namespace) -> int:
    if str(args.force_rebuild).lower() == "true":
        _emit(
            plan_reuse(
                force=True,
                head_fp={},
                promoted_fp={},
                head_recipe={},
                promoted_recipe={},
                digest="",
                builder="",
            )
        )
        return 0
    try:
        _emit(_reuse_plan_io(args))
    except Exception as exc:
        _emit(_build(_safe_reason(exc)))
    return 0


def confirm_provenance_command(args: argparse.Namespace) -> int:
    try:
        payload = json.load(sys.stdin)
        commit = confirmed_builder(payload, args.digest)
    except Exception:
        return 1
    if commit != args.builder:
        return 1
    return 0
