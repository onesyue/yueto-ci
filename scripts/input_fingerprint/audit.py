"""Offline pre-build checks for committed cache keys and local stray files."""

from __future__ import annotations

from pathlib import Path

from .constants import SCHEMA, Unknown
from .dockerfile import selected
from .fingerprint import _control_blob, _digest, _ui_scope, _ui_units, compute
from .ignore import IgnoreRules
from .tree import LocalGit


class _ReversedGit(LocalGit):
    """Exercise the same Git objects with a different tree enumeration order."""

    def entries(self, rev: str) -> dict[str, tuple[str, str, str]]:
        return dict(reversed(super().entries(rev).items()))


def verify_cache_key(repo: str | Path, snapshot: dict, entry: dict) -> dict:
    """Check both canonical row hashes and the fields used by plan_reuse."""
    replay = compute(_ReversedGit(repo), snapshot["revision"], entry)
    if "unknown" in replay:
        raise Unknown("cannot replay committed inputs")
    canonical = {
        "fingerprint": _digest({
            "schema": SCHEMA,
            "context": ".",
            **snapshot["metadata"],
            "files": sorted(snapshot["files"]),
        }),
        "context_tree": _digest(sorted(snapshot["context_files"])),
    }
    drift = [
        key for key in ("fingerprint", "context_tree", "base_images", "build_args")
        if snapshot[key] != replay[key] or (key in canonical and snapshot[key] != canonical[key])
    ]
    return {
        "deterministic": not drift,
        "drift": drift,
        "fingerprint": snapshot["fingerprint"],
        "context_tree": snapshot["context_tree"],
    }


class _Worktree(LocalGit):
    def others(self, *, ignored: bool) -> list[str]:
        flags = ["--ignored"] if ignored else []
        raw = self._git("ls-files", "-z", "--others", "--exclude-standard", "--full-name",
                        *flags, "--", ":/")
        return sorted(path.decode("utf-8", "surrogateescape") for path in raw.split(b"\0") if path)


def diagnose_strays(git: _Worktree, snapshot: dict, entry: dict) -> dict:
    """Classify names only. Never hash a stray file or follow a local link."""
    untracked = git.others(ignored=False)
    ignored = git.others(ignored=True)
    dockerfile = snapshot["dockerfile"]
    specific = dockerfile + ".dockerignore"
    scope = _ui_scope(entry)
    rules = IgnoreRules()
    ignore = snapshot["metadata"]["ignore"]
    if ignore:
        rules = IgnoreRules.parse(git.blob(ignore[1]).decode("utf-8"))
    elif scope is not None:
        # compute applies root rules before narrowing a UI unit's metadata.
        tree = git.entries(snapshot["revision"])
        if ".dockerignore" in tree:
            rules = IgnoreRules.parse(_control_blob(git, tree, ".dockerignore").decode("utf-8"))

    inputs, context_only, excluded = [], [], []
    controls = {specific}
    if snapshot["ignore_file"] != specific:
        controls.add(".dockerignore")
    for path in sorted(untracked + ignored):
        if path in controls:
            inputs.append(path)
        elif scope is not None and not _ui_units().path_in_unit(path, scope, dockerfile):
            excluded.append(path)
        elif path.rsplit("/", 1)[-1] == ".gitattributes":
            inputs.append(path)
        elif rules.ignored(path):
            excluded.append(path)
        elif selected(path, snapshot["sources"]):
            inputs.append(path)
        else:
            context_only.append(path)
    return {
        "untracked": untracked, "ignored": ignored, "inputs": inputs,
        "context_only": context_only, "excluded": excluded,
    }


def inspect_local(repo: str | Path, rev: str, entry: dict, *, verify: bool, strays: bool) -> tuple[dict, int]:
    """Resolve once. An incomplete check must never certify a clean result."""
    git = _Worktree(repo)
    report = {"service": entry["service"]}
    stage = "revision"
    try:
        revision = git.resolve(rev)
        report["revision"] = revision
        stage = "committed inputs"
        snapshot = compute(git, revision, entry, details=True)
        if "unknown" in snapshot:
            return {**report, "unknown": stage}, 3
        drift = False
        if verify:
            stage = "cache key replay"
            report["cache_key"] = verify_cache_key(repo, snapshot, entry)
            drift = not report["cache_key"]["deterministic"]
        if strays:
            stage = "worktree"
            paths = diagnose_strays(git, snapshot, entry)
            report["strays"] = paths
            drift = drift or bool(paths["inputs"] or paths["context_only"])
        return report, int(drift)
    except (Unknown, OSError, UnicodeError):
        # Git errors and parser diagnostics may contain local paths or ARG values.
        return {**report, "unknown": stage}, 3
