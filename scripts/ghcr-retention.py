#!/usr/bin/env python3
"""Recurring GHCR retention for the container packages linked to THIS repository.

Scope (hard allowlist, see PACKAGES): ``yueops-ci-toolchain`` and
``yueops-locale-consumer``. This job's GITHUB_TOKEN (permissions: packages: write)
can only manage packages linked to this repo. The service images (yueops,
yueboard, yue-node, ...) are linked to the PRIVATE repos yueops / yueboard /
yue-node: the token gets 404 on them, Actions is disabled there, and they must
not be reached with YUETO_CI_PAT. Their old untagged versions are a one-off
cleanup performed by the owner with the owner's existing OAuth session, and are
out of this lane. This script refuses any package outside the allowlist and any
package whose ``repository`` link is not GITHUB_REPOSITORY.

Policy per package:
  * keep every TAGGED version, always;
  * keep anything younger than AGE_DAYS (7); age is the NEWER of created_at
    and updated_at;
  * keep digests listed in KEEP_DIGESTS (env, comma/whitespace separated,
    ``sha256:<64 hex>`` or bare 64 hex, default empty);
  * delete UNTAGGED versions older than that.

Multi-arch safety: an untagged version is often a child manifest (a platform
image or a buildx attestation) of a tagged index. Deleting it silently breaks
the tag. Before deleting anything, the manifest of every tagged / KEEP_DIGESTS
version is read from ghcr.io and its child digests are protected too. If any
manifest cannot be read the package is skipped (fail closed, exit 1); the
deletion pass is also skipped when there is no candidate at all.

Verification: every READBACK_EVERY-th delete (default 20, and the last one) is
read back and must answer 404; afterwards the version list is re-read and must
not contain a deleted id and must still contain every version that was not
deleted (version_count before/after is logged). A failed check exits 1.

Auth: GITHUB_TOKEN only (never a PAT, nothing minted); it is never logged.
GHCR may refuse to delete a version of a public package with many downloads
(HTTP 400); that is counted as an error, not retried.

Exit codes: 0 clean; 1 error / failed verification; 2 configuration; 3 stopped
by rate limiting. ``--dry-run`` (or RETENTION_DRY_RUN=1) deletes nothing.
"""
from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

_spec = importlib.util.spec_from_file_location("actions_retention_client",
                                               Path(__file__).with_name("actions-retention.py"))
if _spec is None or _spec.loader is None:
    raise ImportError("cannot load Actions retention client")
_shared = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _shared
_spec.loader.exec_module(_shared)
Client, ApiError, RateLimited, ConfigError = _shared.Client, _shared.ApiError, _shared.RateLimited, _shared.ConfigError
newest, urllib_transport, REPO_RE = _shared.newest, _shared.urllib_transport, _shared.REPO_RE

_CI_LIB = str(Path(__file__).resolve().parent / "lib")
if _CI_LIB not in sys.path:
    sys.path.insert(0, _CI_LIB)
from ci_constants import GHCR_ORIGIN

PACKAGES = ("yueops-ci-toolchain", "yueops-locale-consumer")
AGE_DAYS = 7
READBACK_EVERY = 20
DELETE_CAP = 500
REGISTRY_URL = GHCR_ORIGIN
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_IMAGE = "application/vnd.oci.image.manifest.v1+json"
DOCKER_INDEX = "application/vnd.docker.distribution.manifest.list.v2+json"
DOCKER_IMAGE = "application/vnd.docker.distribution.manifest.v2+json"
MANIFEST_ACCEPT = f"{OCI_INDEX}, {OCI_IMAGE}, {DOCKER_INDEX}, {DOCKER_IMAGE}"
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
INDEX_DEPTH = 3


class ProtectionError(Exception):
    """A tagged manifest could not be read, so child digests are unknown."""


def parse_keep_digests(text: str) -> frozenset:
    digests = set()
    for item in re.split(r"[,\s]+", text or ""):
        if not item:
            continue
        item = item.lower()
        item = item if item.startswith("sha256:") else f"sha256:{item}"
        if not DIGEST_RE.match(item):
            raise ConfigError("KEEP_DIGESTS entries must be sha256:<64 hex>")
        digests.add(item)
    return frozenset(digests)


def version_tags(version):
    """None when the metadata is missing (fail closed: such a version is kept)."""
    metadata = version.get("metadata")
    container = metadata.get("container") if isinstance(metadata, dict) else None
    if not isinstance(container, dict) or not isinstance(container.get("tags"), list):
        return None
    return container["tags"]


def version_keep_reason(version, now, keep_digests, protected_digests) -> str:
    """Empty string means the version is deletable."""
    tags = version_tags(version)
    if tags is None:
        return "no-metadata"
    if tags:
        return "tagged"
    digest = str(version.get("name", "")).lower()
    if not DIGEST_RE.fullmatch(digest):
        return "no-digest"
    if digest in keep_digests:
        return "KEEP_DIGESTS"
    if digest in protected_digests:
        return "child-of-kept-manifest"
    stamp = newest(version.get("created_at"), version.get("updated_at"))
    if stamp is None:
        return "no-timestamp"
    if stamp >= _shared.cutoff_utc(now, AGE_DAYS):
        return "young"
    return ""


class Registry:
    """Reads manifests from ghcr.io with the job token (pull scope)."""

    def __init__(self, registry_client, owner, actor, token):
        self._client = registry_client
        self._owner = owner
        basic = base64.b64encode(f"{actor}:{token}".encode()).decode()
        self._basic = {"Authorization": f"Basic {basic}"}
        self._bearer = {}

    def _login(self, package):
        scope = f"repository:{self._owner}/{package}:pull"
        _, data = self._client.request("GET", "/token", {"service": "ghcr.io", "scope": scope},
                                       headers=self._basic)
        token = data.get("token") if isinstance(data, dict) else None
        if not _shared.valid_token(token):
            raise ApiError(401, "registry token endpoint returned no token")
        self._bearer[package] = {"Authorization": f"Bearer {token}", "Accept": MANIFEST_ACCEPT}

    def manifest(self, package, digest):
        """A missing manifest cannot prove that a protected version has no children."""
        if package not in self._bearer:
            self._login(package)
        _, manifest = self._client.request("GET", f"/v2/{self._owner}/{package}/manifests/{digest}",
                                           headers=self._bearer[package])
        return manifest


def protected_children(registry, package, roots):
    protected, queue = set(), [(root, 0) for root in sorted(roots)]
    seen = set(roots)
    child_types = {}
    while queue:
        digest, depth = queue.pop()
        try:
            manifest = registry.manifest(package, digest)
        except ApiError as exc:
            if isinstance(exc, RateLimited):
                raise
            raise ProtectionError(f"manifest {digest} unreadable: {exc}") from exc
        if not isinstance(manifest, dict):
            raise ProtectionError("invalid protected manifest")
        if "manifests" not in manifest:
            if (depth or manifest.get("mediaType") in (OCI_INDEX, DOCKER_INDEX)
                    or not isinstance(manifest.get("config"), dict) or not isinstance(manifest.get("layers"), list)):
                raise ProtectionError("incomplete protected manifest")
            continue
        if not isinstance(manifest["manifests"], list):
            raise ProtectionError("invalid manifest list")
        for child in manifest["manifests"]:
            child_digest = str(child.get("digest", "")).lower() if isinstance(child, dict) else ""
            if not DIGEST_RE.fullmatch(child_digest):
                raise ProtectionError("invalid child digest")
            media_type = child.get("mediaType")
            if (media_type not in (OCI_INDEX, DOCKER_INDEX, OCI_IMAGE, DOCKER_IMAGE)
                    or child_types.setdefault(child_digest, media_type) != media_type):
                raise ProtectionError("invalid or conflicting child media type")
            if child_digest in seen:
                continue
            seen.add(child_digest)
            protected.add(child_digest)
            if media_type in (OCI_INDEX, DOCKER_INDEX):
                if depth + 1 >= INDEX_DEPTH:
                    raise ProtectionError("manifest index exceeds depth limit")
                queue.append((child_digest, depth + 1))
    return protected


def owner_base(client, owner) -> str:
    _, data = client.request("GET", f"/users/{owner}")
    kind = data.get("type") if isinstance(data, dict) else None
    if kind == "Organization":
        return f"/orgs/{owner}"
    if kind == "User":
        return f"/users/{owner}"
    raise ApiError(0, f"cannot determine owner type for {owner}")


class Result:
    def __init__(self):
        self.deleted = 0
        self.kept = 0
        self.errors = 0
        self.stopped = False
        self.counts = {}


def plan_versions(versions, registry, package, now, keep_digests, max_deletes, reports):
    tagged = {str(v.get("name", "")).lower() for v in versions if version_tags(v)}
    candidates = sum(not version_keep_reason(v, now, keep_digests, frozenset()) for v in versions)
    protected = set()
    if candidates:
        present = {str(v.get("name", "")).lower() for v in versions}
        if any(version_tags(v) is None for v in versions) or not all(map(DIGEST_RE.fullmatch, present)):
            raise ProtectionError("incomplete version metadata, cannot verify child protection")
        # KEEP_DIGESTS covers both packages. Only this package's roots
        # can have child manifests here.
        protected = protected_children(registry, package, tagged | (present & keep_digests))
    doomed = _shared.select_expired(
        versions, lambda v: version_keep_reason(v, now, keep_digests, protected),
        ("created_at", "updated_at"), max_deletes, reports, package)
    print(f"{package}: version_count={len(versions)} tagged={len(tagged)} candidates={candidates} "
          f"protected_children={len(protected)} delete={len(doomed)}")
    return doomed


def prune_package(client, registry, base, package, repo, now, keep_digests, result,
                  dry_run=False, readback_every=READBACK_EVERY, max_deletes=DELETE_CAP, reports=None):
    if package not in PACKAGES:
        raise ConfigError(f"package {package!r} is outside the allowlist")
    path = f"{base}/packages/container/{package}"
    status, info = client.request("GET", path, allow=(404,))
    repository = info.get("repository") if isinstance(info, dict) else None
    linked = repository.get("full_name") if isinstance(repository, dict) else None
    if status == 404 or linked != repo:
        result.errors += 1
        print(f"error: {package} is not accessible or not linked to {repo}; skipped")
        return
    versions = _versions(client, path)
    before = {v["id"] for v in versions}
    try:
        doomed = plan_versions(versions, registry, package, now, keep_digests, max_deletes, reports)
    except ProtectionError as exc:
        result.errors += 1
        print(f"error: {package}: {exc}; no versions deleted")
        return
    result.kept += len(versions) - len(doomed)
    deleted_ids = []
    for index, version in enumerate(doomed[:max_deletes], start=1):
        if dry_run:
            print(f"dry-run: would delete {package} version {version['id']}")
            continue
        try:
            client.request("DELETE", f"{path}/versions/{version['id']}", allow=(404,))
        except RateLimited:
            raise
        except ApiError as exc:
            result.errors += 1
            print(f"error: delete {package} version {version['id']}: {exc}")
            continue
        deleted_ids.append(version["id"])
        print(f"deleted {package} version {version['id']}")
        if index % readback_every == 0 or index == len(doomed[:max_deletes]):
            if not _gone(client, f"{path}/versions/{version['id']}"):
                result.errors += 1
                print(f"error: {package} version {version['id']} still present after delete")
    if len(doomed) > max_deletes:
        print(f"{package}: delete budget reached; {len(doomed) - max_deletes} wait for the next run")
    result.deleted += len(deleted_ids) if not dry_run else len(doomed[:max_deletes])
    if dry_run or not deleted_ids:
        return
    after = {v["id"] for v in _versions(client, path)}
    if after & set(deleted_ids):  # listing may lag; one re-read
        after = {v["id"] for v in _versions(client, path)}
    lingering, lost = after & set(deleted_ids), (before - set(deleted_ids)) - after
    print(f"{package}: version_count before={len(before)} after={len(after)} "
          f"expected={len(before) - len(deleted_ids)} new={len(after - before)}")
    if lingering or lost:
        result.errors += 1
        print(f"error: {package} verification failed lingering={sorted(lingering)} lost={sorted(lost)}")


def _versions(client, path):
    return client.paginate(f"{path}/versions", params={"state": "active"})


def _gone(client, path) -> bool:
    for _ in range(2):
        status, _ = client.request("GET", path, allow=(404,))
        if status == 404:
            return True
    return False


def run(client, registry, owner, repo, packages, now, keep_digests, **options) -> Result:
    result = Result()
    try:
        base = owner_base(client, owner)
        for package in packages:
            try:
                prune_package(client, registry, base, package, repo, now, keep_digests, result, **options)
            except ApiError as exc:
                if isinstance(exc, RateLimited):
                    raise
                result.errors += 1
                print(f"error: {package}: {exc}")
    except RateLimited as exc:
        result.stopped = True
        print(f"stopped: {exc}")
    except ApiError as exc:
        result.errors += 1
        print(f"error: {exc}")
    return result


def main(argv=None, env=None, transport=urllib_transport, sleep=time.sleep, now=None) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--json", action="store_true",
                        help="read-only JSON preview of kept, would-delete and deferred IDs")
    parser.add_argument("--repo", default=env.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--package", action="append", dest="packages",
                        help=f"repeatable; default both of {', '.join(PACKAGES)}")
    parser.add_argument("--dry-run", action="store_true",
                        default=env.get("RETENTION_DRY_RUN", "").lower() in ("1", "true", "yes"))
    parser.add_argument("--readback-every", type=int, default=READBACK_EVERY)
    parser.add_argument("--max-deletes", type=int, default=DELETE_CAP)
    args = parser.parse_args(argv)
    try:
        token = env.get("GITHUB_TOKEN", "")
        if not _shared.valid_token(token):
            raise ConfigError("GITHUB_TOKEN is required")
        if not REPO_RE.fullmatch(args.repo):
            raise ConfigError("--repo / GITHUB_REPOSITORY must be owner/name")
        owner = args.repo.split("/")[0]
        api_url = env.get("GITHUB_API_URL", _shared.DEFAULT_API_URL)
        if not api_url.startswith("https://"):
            raise ConfigError("GITHUB_API_URL must be https")
        packages = list(dict.fromkeys(args.packages or PACKAGES))
        for package in packages:
            if package not in PACKAGES:
                raise ConfigError(f"package is outside the allowlist {PACKAGES}")
        if args.readback_every < 1 or args.max_deletes < 1:
            raise ConfigError("--readback-every and --max-deletes must be positive")
        keep_digests = parse_keep_digests(env.get("KEEP_DIGESTS", ""))
    except ConfigError as exc:
        if args.json:
            print(json.dumps({"dry_run": True, "error": "invalid-configuration"}))
            return 2
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    client = Client(token, api_url, transport=transport, sleep=sleep)
    registry = Registry(Client(token, REGISTRY_URL, transport=transport, sleep=sleep), owner,
                        env.get("GITHUB_ACTOR") or owner, token)
    when = now or datetime.now(timezone.utc)
    if args.json:
        return _shared.preview(run, client, registry, owner, args.repo, packages, when, keep_digests,
                               max_deletes=args.max_deletes)
    result = run(client, registry, owner, args.repo, packages, when, keep_digests,
                 dry_run=args.dry_run, readback_every=args.readback_every, max_deletes=args.max_deletes)
    print(json.dumps({"repo": args.repo, "packages": packages, "dry_run": args.dry_run,
                      "deleted": result.deleted, "kept": result.kept, "errors": result.errors,
                      "stopped": result.stopped}))
    if result.stopped:
        return 3
    return 1 if result.errors else 0


if __name__ == "__main__":
    sys.exit(main())
