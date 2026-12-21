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
# Include case variants in the diff so that .SQL cannot silently bypass validation.
SQL_PATH = SQL_PREFIX + "*.[sS][qQ][lL]"
SQL_NAME = re.compile(r"([0-9]+)_[^\W_][\w-]*\.sql")
HINTS = {
    "arguments": "指定 --repo 和 --base，使用完整的 40 位基线提交哈希。",
    "range": "核对 --base，确认本地有完整历史且基线是 HEAD 的祖先。",
    "diff": "检查本地 Git 对象和迁移路径编码，重新生成完整的迁移差异。",
    "destructive_change": "恢复已发布的迁移文件，用新版本迁移代替删除、重命名或类型变更。",
    "checkout": "在干净的检出目录中重试，确认迁移文件为普通文件且内容与 HEAD 一致。",
    "invalid_filename": "迁移应直接放在 migrations 目录，使用数字版本号、下划线和名称，例如 224_add_index.sql。",
    "duplicate_version": "检查基线和本批次的版本号，为新增迁移选择未使用的更高版本，前导零不区分版本。",
    "non_monotonic_version": "确认迁移执行顺序，将未发布的迁移编号调整到基线最大版本之后。",
    "modified_migration": "核对已部署环境的迁移记录，优先保留原文件并新增修正迁移。",
}


def git(repo: Path, *args: str, offline=False) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          env=dict(os.environ, GIT_ALLOW_PROTOCOL="") if offline else None,
                          capture_output=True).stdout


class MigrationError(ValueError):
    """Only the fixed reason and code are safe for the JSON error channel."""

    def __init__(self, code: str, reason: str, name: str = "", status: str = ""):
        self.code = code
        self.reason = reason
        if re.fullmatch(r"[\w./-]+\.sql", name) and status in ("", "D", "T"):
            reason += f": {status + ' ' if status else ''}{name}"
        super().__init__(reason)


def version(name: str) -> int:
    match = SQL_NAME.fullmatch(name.removeprefix(SQL_PREFIX))
    if not match:
        raise MigrationError("invalid_filename", "unexpected migration path or filename")
    return int(match[1])


def migration_risks(repo: Path, base: str, paths: dict[str, str], *, offline=False) -> list[dict]:
    # Git sorts by path, not version. Compare additions to the entire committed
    # baseline, never to a modified file or the preceding path in the diff.
    used = set()
    if "added" in paths.values():
        raw = git(repo, "ls-tree", "-r", "-z", "--name-only", base, "--", SQL_PREFIX, offline=offline)
        if raw and not raw.endswith(b"\0"):
            raise MigrationError("diff", "malformed migration baseline")
        used = {version(path) for path in raw.decode().split("\0") if path.lower().endswith(".sql")}
    base_max = max(used, default=-1)
    diagnostics = []
    for path, reason in paths.items():
        number = version(path)
        if reason == "modified":
            diagnostics.append({"code": "modified_migration", "path": path, "version": number,
                                "hint": HINTS["modified_migration"]})
            continue
        if number in used:
            raise MigrationError("duplicate_version", "duplicate migration version", path)
        used.add(number)
        if number < base_max:
            diagnostics.append({"code": "non_monotonic_version", "path": path, "version": number,
                                "base_max": base_max, "hint": HINTS["non_monotonic_version"]})
    return diagnostics


def changed(repo: Path, base: str, *, offline=False) -> dict[str, str]:
    def read(*args):
        return git(repo, *args, offline=offline)

    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise MigrationError("range", "migration_base must be an explicit full 40-hex commit")
    if read("cat-file", "-t", base).strip() != b"commit":
        raise MigrationError("range", "migration_base must identify an existing commit")
    head = read("rev-parse", "--verify", "HEAD").decode().removesuffix("\n")
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise MigrationError("range", "invalid migration HEAD")
    read("merge-base", "--is-ancestor", base, head)
    # No rename detection: a renamed SQL file includes a deletion and must fail.
    raw = read("diff", "--name-status", "-z", "--no-renames", base, head, "--", SQL_PATH)
    if not raw:
        # Only a successful diff of a verified range can establish an empty plan.
        return {}
    fields = raw.decode("utf-8").split("\0")
    if fields.pop() != "" or len(fields) % 2 or not all(fields):
        raise MigrationError("diff", "malformed migration diff")
    result = {}
    for status, name in zip(fields[::2], fields[1::2]):
        if status not in ("A", "M"):
            raise MigrationError("destructive_change", "migration deletion/type change requires review", name, status)
        if not name.startswith(SQL_PREFIX) or name in result:
            raise MigrationError("diff", "unexpected migration path")
        version(name)
        path = repo / name
        if path.resolve() != repo.resolve() / name or not path.is_file():
            raise MigrationError("checkout", "migration is missing or not a regular file", name)
        if read("show", f"{head}:{name}") != path.read_bytes():
            raise MigrationError("checkout", "migration bytes differ from the checked-out commit", name)
        result[name] = "added" if status == "A" else "modified"
    return dict(sorted(result.items()))


def refuse(error: MigrationError, *, as_json: bool) -> None:
    # stdout is reserved for verified plans, even in JSON mode.
    if as_json:
        print(json.dumps({"ok": False, "checked": 0, "errors": [error.reason], "risk": "block",
                          "diagnostics": [{"code": error.code, "hint": HINTS[error.code]}]},
                         sort_keys=True), file=sys.stderr)
    else:
        print(f"::error::cannot establish SQL migration coverage: {error}｜{HINTS[error.code]}", file=sys.stderr)


def main() -> int:
    as_json = "--json" in sys.argv[1:]
    parser = argparse.ArgumentParser(description=__doc__, add_help=not as_json,
                                     exit_on_error=not as_json, allow_abbrev=False)
    parser.add_argument("--base", required=True)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--json", action="store_true",
                        help="输出离线检查清单、风险等级和修复建议，阻断时将 JSON 写入标准错误")
    try:
        args = parser.parse_args()
    except argparse.ArgumentError:
        refuse(MigrationError("arguments", "invalid command arguments"), as_json=True)
        return 2
    try:
        paths = changed(args.repo, args.base, offline=args.json)
        diagnostics = migration_risks(args.repo, args.base, paths, offline=args.json)
    except (OSError, RuntimeError):
        refuse(MigrationError("checkout", "cannot verify migration checkout"), as_json=args.json)
        return 1
    except subprocess.SubprocessError:
        refuse(MigrationError("range", "cannot verify migration range or checkout"), as_json=args.json)
        return 1
    except UnicodeError:
        refuse(MigrationError("diff", "invalid migration diff encoding"), as_json=args.json)
        return 1
    except MigrationError as exc:
        refuse(exc, as_json=args.json)
        return 1
    if args.json:
        print(json.dumps({"ok": True, "checked": len(paths), "errors": [],
                          "risk": "warn" if diagnostics else "pass", "diagnostics": diagnostics,
                          "dry_run": True, "base": args.base, "count": len(paths),
                          "migrations": [{"path": path, "reason": reason} for path, reason in paths.items()]},
                         sort_keys=True))
        return 0
    print(f"SQL migration range {args.base}..HEAD: {len(paths)} changed file(s)", file=sys.stderr)
    for item in diagnostics:
        print(f"  {item['path']}｜{item['hint']}", file=sys.stderr)
    for path in paths:
        print(f"  lint {path}", file=sys.stderr)
    sys.stdout.buffer.write(b"".join(path.encode() + b"\0" for path in paths))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
