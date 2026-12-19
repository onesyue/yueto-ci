#!/usr/bin/env python3
"""Select YueOps SQL over an explicit, verified ancestor range; emit NUL paths.

The caller supplies a trusted release/validation baseline, never HEAD's parent.
Missing history, a deleted migration or a renamed migration is an error, not an
empty successful lint. Squawk itself remains the workflow's pinned binary.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SQL_DIR = Path("telegram-bot/yue/migrations")


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True).stdout


def parse_diff(raw: bytes) -> dict[str, str]:
    fields = raw.decode("utf-8").split("\0")
    if fields.pop() != "" or len(fields) % 2:
        raise ValueError("malformed migration diff")
    changes = {}
    for status, name in zip(fields[::2], fields[1::2]):
        if status not in ("A", "M"):
            raise ValueError(f"migration deletion/type change requires review: {status} {name}")
        path = Path(name)
        if (not path.is_relative_to(SQL_DIR) or ".." in path.parts or str(path) != name
                or not name.endswith(".sql") or name in changes):
            raise ValueError(f"invalid or repeated migration path: {name}")
        changes[name] = status
    return changes


def changed(repo: Path, base: str) -> dict[str, str]:
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ValueError("migration_base must be an explicit full 40-hex commit")
    repo = repo.resolve(strict=True)
    # A subdirectory would silently narrow the pathspec and hide migrations.
    if git(repo, "rev-parse", "--show-prefix") != b"\n":
        raise ValueError("migration checkout must be the repository root")
    if git(repo, "cat-file", "-t", base).strip() != b"commit":
        raise ValueError("migration_base must identify an existing commit")
    head = git(repo, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
    git(repo, "merge-base", "--is-ancestor", base, head)
    # No rename detection: a renamed SQL file includes a deletion and must fail.
    raw = git(repo, "diff", "--name-status", "-z", "--no-renames", base, head, "--", f"{SQL_DIR}/*.sql")
    changes = parse_diff(raw)
    for name in changes:
        path = repo / name
        if not path.is_file() or path.resolve(strict=True) != path:
            raise ValueError(f"migration is missing or not a regular file: {name}")
        if git(repo, "show", f"{head}:{name}") != path.read_bytes():
            raise ValueError(f"migration bytes differ from the checked-out commit: {name}")
    return changes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--json", action="store_true", help="summarize verified local SQL changes as JSON")
    args = parser.parse_args()
    if args.json:
        # Even a partial clone must use only locally available objects.
        os.environ.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    try:
        paths = changed(args.repo, args.base)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        if args.json:
            print(json.dumps({"check": "changed-migrations", "ok": False, "counts": {"changed": 0},
                              "items": [{"error": str(exc)}]}, sort_keys=True))
        else:
            print(f"::error::cannot establish SQL migration coverage: {exc}", file=sys.stderr)
        return 1
    if args.json:
        items = [{"path": path, "status": paths[path]} for path in sorted(paths)]
        print(json.dumps({"check": "changed-migrations", "ok": True, "counts": {"changed": len(paths)},
                          "items": items}, sort_keys=True))
        return 0
    print(f"SQL migration range {args.base}..HEAD: {len(paths)} changed file(s)", file=sys.stderr)
    for path in paths:
        print(f"  lint {path}", file=sys.stderr)
    sys.stdout.buffer.write(b"".join(path.encode() + b"\0" for path in paths))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
