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

SQL_PREFIX = "telegram-bot/yue/migrations/"
SQL_PATH = SQL_PREFIX + "*.sql"


def git(repo: Path, *args: str, offline=False) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          env=dict(os.environ, GIT_ALLOW_PROTOCOL="") if offline else None,
                          capture_output=True).stdout


def changed(repo: Path, base: str, *, offline=False) -> dict[str, str]:
    def read(*args):
        return git(repo, *args, offline=offline)

    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ValueError("migration_base must be an explicit full 40-hex commit")
    if read("cat-file", "-t", base).strip() != b"commit":
        raise ValueError("migration_base must identify an existing commit")
    head = read("rev-parse", "--verify", "HEAD").decode().removesuffix("\n")
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise ValueError("invalid migration HEAD")
    read("merge-base", "--is-ancestor", base, head)
    # No rename detection: a renamed SQL file includes a deletion and must fail.
    raw = read("diff", "--name-status", "-z", "--no-renames", base, head, "--", SQL_PATH)
    fields = raw.decode("utf-8").split("\0")
    if fields.pop() != "" or len(fields) % 2:
        raise ValueError("malformed migration diff")
    result = {}
    for status, name in zip(fields[::2], fields[1::2]):
        if status not in ("A", "M"):
            raise ValueError(f"migration deletion/type change requires review: {status} {name}")
        if (not name.startswith(SQL_PREFIX) or not name.endswith(".sql") or "\\" in name
                or any(part in ("", ".", "..") for part in name.split("/")) or name in result):
            raise ValueError("unexpected migration path")
        path = repo / name
        if path.resolve() != repo.resolve() / name or not path.is_file():
            raise ValueError(f"migration is missing or not a regular file: {name}")
        if read("show", f"{head}:{name}") != path.read_bytes():
            raise ValueError(f"migration bytes differ from the checked-out commit: {name}")
        result[name] = "added" if status == "A" else "modified"
    return dict(sorted(result.items()))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--json", action="store_true",
                        help="show a verified offline JSON lint plan instead of NUL-delimited paths")
    args = parser.parse_args()
    try:
        paths = changed(args.repo, args.base, offline=args.json)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"::error::cannot establish SQL migration coverage: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"dry_run": True, "base": args.base, "count": len(paths),
                          "migrations": [{"path": path, "reason": reason} for path, reason in paths.items()]},
                         sort_keys=True))
        return 0
    print(f"SQL migration range {args.base}..HEAD: {len(paths)} changed file(s)", file=sys.stderr)
    for path in paths:
        print(f"  lint {path}", file=sys.stderr)
    sys.stdout.buffer.write(b"".join(path.encode() + b"\0" for path in paths))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
