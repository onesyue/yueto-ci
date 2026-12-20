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
from datetime import datetime, timedelta, timezone
from pathlib import Path

_spec = importlib.util.spec_from_file_location("actions_retention_client",
                                               Path(__file__).with_name("actions-retention.py"))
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
INDEX_TYPES = ("application/vnd.oci.image.index.v1+json",
               "application/vnd.docker.distribution.manifest.list.v2+json")
IMAGE_TYPES = ("application/vnd.oci.image.manifest.v1+json",
               "application/vnd.docker.distribution.manifest.v2+json")
MANIFEST_ACCEPT = ", ".join((INDEX_TYPES[0], IMAGE_TYPES[0], INDEX_TYPES[1], IMAGE_TYPES[1]))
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
        return "invalid-digest"
    if digest in keep_digests:
        return "KEEP_DIGESTS"
    if digest in protected_digests:
        return "child-of-kept-manifest"
    stamp = newest(version.get("created_at"), version.get("updated_at"))
    if stamp is None:
        return "no-timestamp"
    if stamp >= now - timedelta(days=AGE_DAYS):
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
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise ApiError(401, "registry token endpoint returned no token")
        self._bearer[package] = {"Authorization": f"Bearer {token}", "Accept": MANIFEST_ACCEPT}

    def manifest(self, package, digest):
        """Parsed manifest JSON, or None on 404."""
        if package not in self._bearer:
            self._login(package)
        status, manifest = self._client.request("GET", f"/v2/{self._owner}/{package}/manifests/{digest}",
                                                headers=self._bearer[package], allow=(404,))
        if status == 404:
            return None
        if not isinstance(manifest, dict) or not manifest:
            raise ProtectionError("invalid manifest response")
        return manifest


def manifest_roots(versions, keep_digests):
    roots = set(keep_digests)
    for version in versions:
        tags = version_tags(version)
        if tags is None:
            raise ProtectionError("cannot determine tagged manifests")
        if tags:
            digest = str(version.get("name", "")).lower()
            if not DIGEST_RE.fullmatch(digest):
                raise ProtectionError("invalid tagged digest")
            roots.add(digest)
    return roots


def protected_children(registry, package, roots):
    protected, queue = set(), [(root, 0) for root in sorted(roots)]
    seen = set(roots)
    while queue:
        digest, depth = queue.pop()
        try:
            manifest = registry.manifest(package, digest)
        except ApiError as exc:
            if isinstance(exc, RateLimited):
                raise
            raise ProtectionError(f"manifest {digest} unreadable: {exc}") from exc
        if manifest is None:
            continue
        media_type = manifest.get("mediaType")
        if "manifests" not in manifest:
            config = manifest.get("config")
            if (media_type not in (*IMAGE_TYPES, None) or not isinstance(config, dict)
                    or not DIGEST_RE.fullmatch(str(config.get("digest", "")))):
                raise ProtectionError("invalid image or missing manifest list")
            continue
        children = manifest["manifests"]
        if not isinstance(children, list):
            raise ProtectionError("invalid manifest list")
        for child in children:
            if not isinstance(child, dict):
                raise ProtectionError("invalid manifest descriptor")
            child_digest = str(child.get("digest", "")).lower()
            if not DIGEST_RE.fullmatch(child_digest):
                raise ProtectionError("invalid child digest")
            media_type = child.get("mediaType")
            if media_type not in INDEX_TYPES + IMAGE_TYPES:
                raise ProtectionError("invalid child media type")
            if child_digest in seen:
                continue
            seen.add(child_digest)
            protected.add(child_digest)
            if media_type in INDEX_TYPES:
                if depth + 1 >= INDEX_DEPTH:
                    raise ProtectionError("manifest nesting exceeds depth limit")
                queue.append((child_digest, depth + 1))
    return protected


class SnapshotRegistry:
    def __init__(self, manifests):
        if not isinstance(manifests, dict):
            raise ConfigError("manifests must map digests to manifest objects")
        self.manifests = manifests

    def manifest(self, package, digest):
        manifest = self.manifests.get(digest)
        if not isinstance(manifest, dict) or not manifest:
            raise ProtectionError(f"{package} snapshot lacks a required manifest")
        return manifest


def offline_plan(packages, keep_digests, budget):
    data, now = _shared.read_snapshot({"packages"})
    snapshots = data.get("packages", {})
    if not isinstance(snapshots, dict) or snapshots.keys() - set(PACKAGES):
        raise ConfigError("packages must map allowlisted package names to snapshots")
    plans = {}
    for package in sorted(set(packages)):
        snapshot = snapshots.get(package, {})
        if not isinstance(snapshot, dict) or snapshot.keys() - {"versions", "manifests"}:
            raise ConfigError("expected versions and manifests for each package")
        versions = _shared.snapshot_items(snapshot.get("versions", []), now)
        registry = SnapshotRegistry(snapshot.get("manifests", {}))
        protected = set()
        if any(not version_keep_reason(v, now, keep_digests, protected) for v in versions):
            protected = protected_children(registry, package, manifest_roots(versions, keep_digests))
        plans[package] = _shared.retention_plan(
            versions, lambda v, protected=protected: version_keep_reason(v, now, keep_digests, protected), budget)
    return {"dry_run": True, "now": data.get("now"), "packages": plans}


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


def prune_package(client, registry, base, package, repo, now, keep_digests, result,
                  dry_run=False, readback_every=READBACK_EVERY, max_deletes=DELETE_CAP):
    if package not in PACKAGES:
        raise ConfigError(f"package {package!r} is outside the allowlist")
    path = f"{base}/packages/container/{package}"
    status, info = client.request("GET", path, allow=(404,))
    repository = info.get("repository") if isinstance(info, dict) else None
    linked = repository.get("full_name") if isinstance(repository, dict) else None
    if status == 404 or linked != repo:
        result.errors += 1
        client.log(f"error: {package} is not accessible or not linked to {repo} (linked={linked}); skipped")
        return
    versions = _versions(client, path)
    before = {v["id"] for v in versions}
    tagged = {str(v.get("name", "")).lower() for v in versions if version_tags(v)}
    candidates = [v for v in versions if not version_keep_reason(v, now, keep_digests, frozenset())]
    protected = set()
    if candidates:
        try:
            protected = protected_children(registry, package, manifest_roots(versions, keep_digests))
        except ProtectionError as exc:
            result.errors += 1
            client.log(f"error: {package}: {exc}; no versions deleted")
            return
    doomed = [v for v in candidates if not version_keep_reason(v, now, keep_digests, protected)]
    result.kept += len(versions) - len(doomed)
    client.log(f"{package}: version_count={len(versions)} tagged={len(tagged)} candidates={len(candidates)} "
          f"protected_children={len(protected)} delete={len(doomed)}")
    deleted_ids = []
    for index, version in enumerate(doomed[:max_deletes], start=1):
        if dry_run:
            client.log(f"dry-run: would delete {package} version {version['id']}")
            result.deleted += 1
            continue
        try:
            client.request("DELETE", f"{path}/versions/{version['id']}", allow=(404,))
        except RateLimited:
            raise
        except ApiError as exc:
            result.errors += 1
            client.log(f"error: delete {package} version {version['id']}: {exc}")
            continue
        deleted_ids.append(version["id"])
        result.deleted += 1
        client.log(f"deleted {package} version {version['id']}")
        if index % readback_every == 0 or index == len(doomed[:max_deletes]):
            if not _gone(client, f"{path}/versions/{version['id']}"):
                result.errors += 1
                client.log(f"error: {package} version {version['id']} still present after delete")
    if len(doomed) > max_deletes:
        client.log(f"{package}: delete budget reached; {len(doomed) - max_deletes} wait for the next run")
    if dry_run or not deleted_ids:
        return
    after = {v["id"] for v in _versions(client, path)}
    if after & set(deleted_ids):  # listing may lag; one re-read
        after = {v["id"] for v in _versions(client, path)}
    lingering, lost = after & set(deleted_ids), (before - set(deleted_ids)) - after
    client.log(f"{package}: version_count before={len(before)} after={len(after)} "
          f"expected={len(before) - len(deleted_ids)} new={len(after - before)}")
    if lingering or lost:
        result.errors += 1
        client.log(f"error: {package} verification failed lingering={sorted(lingering)} lost={sorted(lost)}")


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
                client.log(f"error: {package}: {exc}")
    except RateLimited as exc:
        result.stopped = True
        client.log(f"stopped: {exc}")
    except ApiError as exc:
        result.errors += 1
        client.log(f"error: {exc}")
    return result


def main(argv=None, env=None, transport=urllib_transport, sleep=time.sleep, now=None) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--repo", default=env.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--json", action="store_true",
                        help="offline dry run from stdin: JSON object with ISO now (timezone required) "
                             "and packages mapping names to versions arrays and manifests keyed by digest; "
                             "budget in ascending id order")
    parser.add_argument("--package", action="append", dest="packages",
                        help=f"repeatable; default both of {', '.join(PACKAGES)}")
    parser.add_argument("--dry-run", action="store_true",
                        default=env.get("RETENTION_DRY_RUN", "").lower() in ("1", "true", "yes"))
    parser.add_argument("--readback-every", type=int, default=READBACK_EVERY)
    parser.add_argument("--max-deletes", type=int, default=DELETE_CAP)
    try:
        args = _shared.parse_retention_args(parser, argv)
    except argparse.ArgumentError:
        return _shared.emit_summary(2)
    try:
        token = env.get("GITHUB_TOKEN", "")
        if not args.json and not token:
            raise ConfigError("GITHUB_TOKEN is required")
        if not args.json and not re.fullmatch(r"[!-~]+", token):
            raise ConfigError("invalid GITHUB_TOKEN")
        if (not args.json or args.repo) and not REPO_RE.fullmatch(args.repo):
            raise ConfigError("--repo / GITHUB_REPOSITORY must be owner/name")
        owner = args.repo.split("/")[0]
        api_url = env.get("GITHUB_API_URL", _shared.DEFAULT_API_URL)
        if not args.json and not api_url.startswith("https://"):
            raise ConfigError("GITHUB_API_URL must be https")
        packages = args.packages or list(PACKAGES)
        for package in packages:
            if package not in PACKAGES:
                raise ConfigError(f"package {package!r} is outside the allowlist {PACKAGES}")
        if args.readback_every < 1 or args.max_deletes < 1:
            raise ConfigError("--readback-every and --max-deletes must be positive")
        keep_digests = parse_keep_digests(env.get("KEEP_DIGESTS", ""))
        if args.json:
            plan = offline_plan(packages, keep_digests, args.max_deletes)
            if args.summary:
                return _shared.snapshot_summary(plan)
            print(json.dumps(plan, sort_keys=True))
            return 0
    except ProtectionError as exc:
        if args.summary:
            return _shared.emit_summary(1)
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except ConfigError as exc:
        if args.summary:
            return _shared.emit_summary(2)
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    client = Client(token, api_url, transport=transport, sleep=sleep, quiet=bool(args.summary))
    registry = Registry(Client(token, REGISTRY_URL, transport=transport, sleep=sleep), owner,
                        env.get("GITHUB_ACTOR") or owner, token)
    when = now or datetime.now(timezone.utc)
    result = run(client, registry, owner, args.repo, packages, when, keep_digests,
                 dry_run=args.dry_run, readback_every=args.readback_every, max_deletes=args.max_deletes)
    if args.summary:
        return _shared.run_summary(result, args.dry_run)
    print(json.dumps({"repo": args.repo, "packages": packages, "dry_run": args.dry_run,
                      "deleted": result.deleted, "kept": result.kept, "errors": result.errors,
                      "stopped": result.stopped}))
    if result.stopped:
        return 3
    return 1 if result.errors else 0


if __name__ == "__main__":
    sys.exit(main())
