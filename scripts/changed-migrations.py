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
SQL_PATH = f"{SQL_DIR}/*.sql"


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True).stdout


def changed(repo: Path, base: str) -> list[str]:
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ValueError("migration_base must be an explicit full 40-hex commit")
    repo = repo.resolve(strict=True)
    # Subdirectories and bare Git directories must not pass as empty worktrees.
    if git(repo, "rev-parse", "--show-toplevel") != os.fsencode(repo) + b"\n":
        raise ValueError("migration repository must be the worktree root")
    if git(repo, "cat-file", "-t", base).strip() != b"commit":
        raise ValueError("migration_base must identify an existing commit")
    git(repo, "merge-base", "--is-ancestor", base, "HEAD")
    # No rename detection: a renamed SQL file includes a deletion and must fail.
    raw = git(repo, "diff", "--name-status", "-z", "--no-renames", base, "HEAD", "--", SQL_PATH)
    fields = raw.decode("utf-8").split("\0")
    if fields.pop() != "" or len(fields) % 2:
        raise ValueError("malformed migration diff")
    result = []
    for status, name in zip(fields[::2], fields[1::2]):
        if status not in ("A", "M"):
            raise ValueError(f"migration deletion/type change requires review: {status} {name}")
        relative = Path(name)
        if not relative.is_relative_to(SQL_DIR) or ".." in relative.parts or not name.endswith(".sql"):
            raise ValueError("unexpected migration path")
        path = repo / relative
        # A symlink in any parent can redirect even a regular leaf outside the checkout.
        if not path.is_file() or path.resolve(strict=True) != path:
            raise ValueError(f"migration is missing or not a regular file: {name}")
        if git(repo, "show", f"HEAD:{name}") != path.read_bytes():
            raise ValueError(f"migration bytes differ from the checked-out commit: {name}")
        result.append(name)
    return result


def diagnostic(stage: str, code: int, **details: object) -> int:
    print(json.dumps({"check": "changed-migrations", "stage": stage, "ok": code == 0,
                      "exit_code": code, "details": details}, sort_keys=True))
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, exit_on_error="--json" not in sys.argv[1:])
    parser.add_argument("--base", required=True)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--json", action="store_true", help="Report verified paths as JSON instead of NUL records")
    try:
        args = parser.parse_args()
    except argparse.ArgumentError:
        return diagnostic("arguments", 2, error="invalid arguments")
    try:
        paths = changed(args.repo, args.base)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        if args.json:
            if isinstance(exc, subprocess.SubprocessError):
                reason = "cannot verify migration history"
            elif isinstance(exc, OSError):
                reason = exc.strerror or "cannot read migration checkout"
            else:
                # Do not echo unverified filenames or the Git command line.
                reason = str(exc).partition(":")[0]
            return diagnostic("diff", 1, error=reason)
        print(f"::error::cannot establish SQL migration coverage: {exc}", file=sys.stderr)
        return 1
    if args.json:
        return diagnostic("diff", 0, count=len(paths), paths=paths)
    print(f"SQL migration range {args.base}..HEAD: {len(paths)} changed file(s)", file=sys.stderr)
    for path in paths:
        print(f"  lint {path}", file=sys.stderr)
    sys.stdout.buffer.write(b"".join(path.encode() + b"\0" for path in paths))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
