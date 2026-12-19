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

SQL_DIR = "telegram-bot/yue/migrations/"
SQL_PATH = SQL_DIR + "*.sql"


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          env=dict(os.environ, GIT_NO_LAZY_FETCH="1"),
                          capture_output=True).stdout


def classify_migration_change(status: str) -> str:
    """Classify history changes only. SQL content still needs the normal lint."""
    if status == "A":
        return "low"
    if status == "M":
        return "high"  # Existing migrations may already have been applied.
    if status in ("D", "T"):
        return "blocked"
    raise ValueError(f"malformed migration diff status: {status!r}")


def parse_diff(raw: bytes) -> list[tuple[str, str]]:
    """Parse the complete --no-renames --name-status -z stream before any file access."""
    fields = raw.decode("utf-8").split("\0")
    if fields.pop() != "" or len(fields) % 2:
        raise ValueError("malformed migration diff")
    changes = []
    seen = set()
    for status, name in zip(fields[::2], fields[1::2]):
        if not name.startswith(SQL_DIR) or not name.endswith(".sql") or name in seen or any(
                part in ("", ".", "..") for part in name.split("/")):
            raise ValueError(f"invalid or duplicate migration path: {name!r}")
        if classify_migration_change(status) == "blocked":
            raise ValueError(f"migration deletion/type change requires review: {status!r} {name!r}")
        seen.add(name)
        changes.append((status, name))
    return changes


def verified_changes(repo: Path, base: str) -> tuple[str, list[tuple[str, str]]]:
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ValueError("migration_base must be an explicit full 40-hex commit")
    if git(repo, "cat-file", "-t", base).strip() != b"commit":
        raise ValueError("migration_base must identify an existing commit")
    head = git(repo, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise ValueError("invalid migration head")
    git(repo, "merge-base", "--is-ancestor", base, head)
    # No rename detection: a renamed SQL file includes a deletion and must fail.
    raw = git(repo, "diff", "--name-status", "-z", "--no-renames", "--no-ext-diff",
              base, head, "--", SQL_PATH)
    changes = parse_diff(raw)
    repo = repo.resolve()
    for _, name in changes:
        path = repo / name
        if not path.is_file() or path.resolve() != path:
            raise ValueError(f"migration is missing or not a regular file: {name!r}")
        if git(repo, "show", f"{head}:{name}") != path.read_bytes():
            raise ValueError(f"migration bytes differ from the checked-out commit: {name!r}")
    return head, changes


def changed(repo: Path, base: str) -> list[str]:
    return [name for _, name in verified_changes(repo, base)[1]]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--summary-json", action="store_true",
                        help="print verified changes and history risk as JSON instead of NUL paths")
    args = parser.parse_args()
    try:
        if args.summary_json:
            head, changes = verified_changes(args.repo, args.base)
            rows = [{"path": name, "status": status, "risk": classify_migration_change(status)}
                    for status, name in sorted(changes, key=lambda pair: pair[1])]
            risk = "high" if any(row["risk"] == "high" for row in rows) else "low" if rows else "none"
            print(json.dumps({"base": args.base, "head": head, "changes": rows, "risk": risk}, sort_keys=True))
            return 0
        paths = changed(args.repo, args.base)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"::error::cannot establish SQL migration coverage: {exc}", file=sys.stderr)
        return 1
    print(f"SQL migration range {args.base}..HEAD: {len(paths)} changed file(s)", file=sys.stderr)
    for path in paths:
        print(f"  lint {path}", file=sys.stderr)
    sys.stdout.buffer.write(b"".join(path.encode() + b"\0" for path in paths))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
